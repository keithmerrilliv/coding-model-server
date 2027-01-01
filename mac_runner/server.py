"""FastAPI endpoint for the Mac-side test runner.

Runs on the macOS workstation. Accepts JSON payloads from the Linux
orchestrator (over an SSH tunnel to 127.0.0.1:5050), materializes a git
worktree of a registered repo, applies the LLM's patch files, and executes
swift_test or xcodebuild_test inside it. Returns combined output for
implementer retry feedback.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field

from . import capabilities, failures, lfs, refresh, vm
from .config import Config
from .frameworks import (
    DEFAULT_TIMEOUTS,
    FrameworkError,
    SANDBOX_EXEC,
    VM_REQUIRED,
    build_cmd,
    build_resolve_cmd,
    wrap_sandbox,
)
from .environment import (
    resolve_environment,
    signing_certificate_status,
    signing_warning,
)
from .integration import IntegrationError, check_patch_integrated
from .workspace import RepoStateError, worktree, WorkspaceError

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
logger = logging.getLogger("mac_runner.server")

app = FastAPI(title="coding-model mac-runner", version="0.1.0")

# Cap on the unsandboxed package-resolution pre-step (DEV-294). Bounded
# separately from the test timeout: resolution can hit the network, and a hung
# fetch should not consume the whole budget the actual test run needs.
#
# DEV-752 left this at 300 on the evidence: on a healthy host the whole VM
# dispatch finishes in ~107s, and 300 is generous. When it IS exceeded the host
# is starved or the guest is unreachable, and a longer ceiling only delays that
# news. `resolve_budget` below stops it eating the test's time regardless.
RESOLVE_TIMEOUT = int(os.getenv("CODING_MODEL_RUNNER_RESOLVE_TIMEOUT", "300"))

# The test phase's floor. Boot, worktree sync and resolution all precede the
# test inside one wall-clock budget, so without a floor a slow pre-step silently
# spends the tests' time and the dispatch returns with no verdict at all — run
# 44 reached a code-review gate that way (DEV-752). Below this, the dispatch is
# an infrastructure failure by name rather than a test result by omission.
MIN_TEST_BUDGET = int(os.getenv("CODING_MODEL_RUNNER_MIN_TEST_BUDGET", "600"))


def resolve_budget(timeout: int) -> int:
    """Seconds the resolve pre-step may take without starving the test (DEV-752).

    Never more than RESOLVE_TIMEOUT, never so much that fewer than
    MIN_TEST_BUDGET seconds remain, and never below a floor of 60s — a budget
    of zero would report every resolve as a timeout and tell the reader
    nothing about the packages.
    """
    return max(60, min(RESOLVE_TIMEOUT, timeout - MIN_TEST_BUDGET))

# Above this, a failure's output is test output and belongs to the caller;
# at or below it, the failure is infrastructure and the runner log should
# carry the reason itself.
INFRA_OUTPUT_CHARS = 2000


def _wraps(framework: str) -> bool:
    """Will a host run of *framework* go under our sandbox-exec wrapper?"""
    return Config.SANDBOX and framework not in VM_REQUIRED and _sandbox_available()


def _sandbox_available() -> bool:
    """Separate seam so tests can exercise both paths off-macOS."""
    return os.path.exists(SANDBOX_EXEC)


class PatchFile(BaseModel):
    path: str
    content: str


class RunTestsRequest(BaseModel):
    spec_id: str
    repo: str = Field(..., description="Symbolic name registered in repos.yml")
    base_ref: str = "HEAD"
    patch_files: list[PatchFile] = []
    framework: str
    timeout: Optional[int] = None
    # framework-specific options
    filter: Optional[str] = None
    # DEV-713: tests to EXCLUDE — quarantine for a known flake (DEV-603).
    skip_filter: Optional[str] = None
    scheme: Optional[str] = None
    destination: Optional[str] = None
    configuration: Optional[str] = None
    workspace: Optional[str] = None
    project: Optional[str] = None
    # DEV-850: run on the attached physical device, unsandboxed, with Metal
    # API validation on. The pipeline sets it only after human code review.
    on_device: bool = False


class RunTestsResponse(BaseModel):
    passed: bool
    output: str
    duration_sec: float
    exit_code: Optional[int] = None
    # Files whose existing content the patch replaced, with before/after sizes
    # (DEV-492). The runner is the only component that ever sees both versions,
    # so it is the only one that can report this. Advisory: the orchestrator
    # decides what a shrink means, since only the spec knows whether a rewrite
    # was intended.
    overwrites: list[dict] = []
    integration_warnings: list[str] = []
    # Echo of the request's on_device. Pydantic ignores fields it does not
    # know, so a runner that predates DEV-850 would silently run a device
    # request as an ordinary one; the caller tells the two apart by this.
    on_device: bool = False
    # Which commit was built (DEV-1084), as a RepoRefState: `local_sha` is
    # the worktree's commit. Absent from a runner that predates it.
    ref_state: Optional[dict] = None


# Heads the output when the registered clone, not the patch, could not give a
# tree to build (DEV-1084, DEV-1085). The orchestrator reads it as no verdict.
RUNNER_REPO = "[runner repo] "

# Metal API validation for a device run (DEV-850); see where it is added.
MTL_VALIDATION_VAR = "TEST_RUNNER_MTL_DEBUG_LAYER"

# Heads the output of every device request that did not run on the device, so
# the caller can tell "the device leg never happened" from "it failed".
DEVICE_UNAVAILABLE = "[device-unavailable] "

# What xcodebuild says when the device or this Mac's signing setup, not the
# code, stopped the run. Signing is environment too: protected paths keep the
# project file out of a spec's reach, so no patch can cause these (DEV-853).
# Test failures and crashes, Metal validation aborts included, must never match.
_DEVICE_UNREACHABLE_RE = re.compile(
    r"device is locked|passcode protected|could not be,? unlocked"
    r"|unable to find a destination matching"
    r"|is not available because it is unpaired|device is not connected"
    r"|No Account for Team|No profiles for '|No signing certificate"
    r"|errSecInternalComponent|requires a provisioning profile",
    re.IGNORECASE)


def _device_refusal(reason: str) -> RunTestsResponse:
    logger.warning("device run refused: %s", reason)
    return RunTestsResponse(
        passed=False, output=DEVICE_UNAVAILABLE + reason,
        duration_sec=0.0, exit_code=None)


def _mark_device_unreachable(output: str, device: str) -> str:
    """Prefix *output* with the marker when the device, not the code, failed."""
    m = _DEVICE_UNREACHABLE_RE.search(output)
    if m is None:
        return output
    line = next((ln.strip() for ln in output.splitlines()
                 if m.group(0).lower() in ln.lower()), m.group(0))
    return (f"{DEVICE_UNAVAILABLE}device {device} was unreachable or could not "
            f"be signed for: "
            f"{line}\n\n{output}")


class ReadFilesRequest(BaseModel):
    repo: str = Field(..., description="Symbolic name registered in repos.yml")
    base_ref: str = "HEAD"
    paths: list[str] = []


class ReadFileResult(BaseModel):
    path: str
    # Exactly one of these is set. `content is None` means the file could not
    # be read; `error` says why, so the caller can tell "does not exist at this
    # ref" (the design named a file that isn't there) apart from "too large".
    content: Optional[str] = None
    error: Optional[str] = None


class RepoRefState(BaseModel):
    """Which commit a read was actually served from, and whether the clone
    that served it is current (DEV-701).

    Run 39 built Centipede slice 8 on a clone that predated slice 7. Every
    stage was internally consistent and externally wrong: the architect
    designed against 26 tests, the suite passed, the release gate approved,
    and the branch only read as destructive when compared against origin.
    `base_ref: main` had resolved to a main, just not the one anyone meant.

    Nothing anywhere compared the local clone to its remote, so this reports
    both. Every field is optional because none of it may be knowable — a repo
    with no remote, or no network — and a read must never fail over its own
    telemetry.
    """
    ref: str
    local_sha: Optional[str] = None
    remote: Optional[str] = None
    remote_sha: Optional[str] = None
    # None = could not be determined, which is NOT the same as in sync.
    in_sync: Optional[bool] = None
    note: Optional[str] = None
    # Where the clone's own branch was before the runner fetched (DEV-1084).
    # Since then `local_sha` is the commit actually served, which is the
    # remote's when the clone was behind; this keeps the drift visible.
    clone_sha: Optional[str] = None


def _state_from(served: "refresh.Served") -> RepoRefState:
    return RepoRefState(
        ref=served.ref, local_sha=served.sha, remote=served.remote,
        remote_sha=served.remote_sha, in_sync=served.in_sync,
        note=served.refuse or served.note, clone_sha=served.local_sha)


class ReadFilesResponse(BaseModel):
    files: list[ReadFileResult] = []
    ref_state: Optional[RepoRefState] = None


# Caps exist to protect the *implementer's* token budget, not the runner's
# memory. A single-call implementer runs at 32k tokens (DEV-492's read path
# feeds straight into that prompt), so handing back a 400KB generated file
# would crowd out the design and the spec and make the fix less likely, not
# more. Better to report the file as over-cap and let the caller decide.
READ_FILES_PER_FILE_MAX_BYTES = int(
    os.getenv("CODING_MODEL_RUNNER_READ_FILE_MAX_BYTES", "262144"))
READ_FILES_TOTAL_MAX_BYTES = int(
    os.getenv("CODING_MODEL_RUNNER_READ_TOTAL_MAX_BYTES", "1048576"))
READ_FILES_MAX_PATHS = int(
    os.getenv("CODING_MODEL_RUNNER_READ_MAX_PATHS", "40"))


def _reject_unsafe_read_path(rel: str) -> Optional[str]:
    """Reason to refuse *rel*, or None if it is safe to read.

    `git show <ref>:<path>` is already confined to the repository tree — it
    resolves against the ref, not the filesystem, so it cannot reach /etc or
    follow a symlink out. These checks are defence in depth and, more usefully,
    they turn a confusing git error into a clear one.
    """
    if not rel or not rel.strip():
        return "empty path"
    if rel.startswith("/"):
        return "absolute paths are not accepted"
    if ".." in Path(rel).parts:
        return "path escapes the repository"
    return None


def _reject_unsafe_ref(ref: str) -> Optional[str]:
    """Reason to refuse *ref* as a git revision, or None if it is usable.

    The ref is request-controlled (a model writes it into the plan). In
    `git show <ref>:<path>` and `rev-parse <ref>^{commit}` the ref shares an
    argument with other text, so `--` cannot fence it off, and a value
    starting with "-" is parsed as an option: `--output=<file>` writes a
    file. Whitespace and control characters never appear in a ref name.
    """
    if not ref:
        return "base_ref is empty"
    if ref.startswith("-"):
        return f"base_ref {ref!r} starts with '-' and would be read as a git option"
    if any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7f for c in ref):
        return f"base_ref {ref!r} contains whitespace or a control character"
    return None


def _git_show(repo: Path, ref: str, rel: str) -> subprocess.CompletedProcess:
    """`git show ref:path` returning bytes, never raising on a missing path."""
    if err := _reject_unsafe_ref(ref):
        return subprocess.CompletedProcess(
            args=["git", "show"], returncode=1, stdout=b"", stderr=err.encode())
    return subprocess.run(
        ["git", "-C", str(repo), "show", f"{ref}:{rel}"],
        capture_output=True, check=False,
    )


def _git_text(repo: Path, *args: str, timeout: int = 15) -> Optional[str]:
    """`git <args>` as stripped text, or None on any failure at all.

    Swallows OSError and timeouts as well as a non-zero exit, because every
    caller below is telemetry on the dispatch path: a missing git binary or a
    hung network call must not cost a read that would otherwise have answered.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True, text=True, check=False, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _resolve_ref(repo: Path, ref: str) -> Optional[str]:
    """The commit *ref* names in this clone, or None if it does not resolve."""
    return _git_text(repo, "rev-parse", f"{ref}^{{commit}}")


def _tracking_remote(repo: Path, ref: str) -> str:
    """The remote *ref* tracks, defaulting to origin. A detached sha or a tag
    tracks nothing, and origin is the right guess for the repos we serve."""
    return _git_text(repo, "config", "--get", f"branch.{ref}.remote") or "origin"


# ls-remote is a network round trip and read_files is called once per chunk,
# so a spec's context assembly would otherwise pay for it several times over.
_REMOTE_CACHE: dict[tuple[str, str], tuple[float, Optional[str]]] = {}
_REMOTE_CACHE_TTL = 60.0


def _remote_sha(repo: Path, remote: str, ref: str) -> Optional[str]:
    """What *remote* says *ref* is, without fetching. None when unknowable.

    Deliberately NOT read from refs/remotes/<remote>/<ref>: that tracking ref
    is only as fresh as the last fetch, and a clone being stale is precisely
    the condition this exists to catch — it would agree with the stale local
    ref and report all clear.
    """
    key = (str(repo), f"{remote}/{ref}")
    hit = _REMOTE_CACHE.get(key)
    now = time.monotonic()
    if hit and now - hit[0] < _REMOTE_CACHE_TTL:
        return hit[1]
    out = _git_text(repo, "ls-remote", "--exit-code", "--", remote, ref)
    sha = out.split()[0].strip() if out else None
    _REMOTE_CACHE[key] = (now, sha or None)
    return sha or None


def _ref_state(repo: Path, ref: str) -> RepoRefState:
    """Best-effort. Never raises: a read must not fail over its telemetry."""
    local = _resolve_ref(repo, ref)
    if local is None:
        return RepoRefState(ref=ref, note="ref does not resolve in this clone")
    remote = _tracking_remote(repo, ref)
    rsha = _remote_sha(repo, remote, ref)
    if rsha is None:
        return RepoRefState(
            ref=ref, local_sha=local, remote=remote,
            note="could not read the remote — staleness is UNKNOWN, not clear",
        )
    in_sync = (rsha == local)
    return RepoRefState(
        ref=ref, local_sha=local, remote=remote, remote_sha=rsha,
        in_sync=in_sync,
        note=None if in_sync else (
            f"this clone's {ref} is NOT {remote}/{ref} — it is serving "
            f"{local[:12]} while the remote is at {rsha[:12]}; every file read "
            f"here predates whatever landed since"
        ),
    )


def _key_fingerprint(value: str) -> str:
    """First 8 hex of sha256, or "absent". Never reversible, and never a
    prefix of the key itself — a prefix would leak with every rejection."""
    if not value:
        return "absent"
    return hashlib.sha256(value.encode()).hexdigest()[:8]


async def verify_runner_key(
    request: Request, x_runner_key: Optional[str] = Header(None),
) -> None:
    if not Config.API_KEY:
        if Config.ALLOW_UNAUTH:
            return
        raise HTTPException(500, "runner misconfigured: CODING_MODEL_RUNNER_API_KEY is empty")
    # Bytes, not str: compare_digest raises TypeError on a non-ASCII str.
    if not x_runner_key or not hmac.compare_digest(
        x_runner_key.encode("utf-8"), Config.API_KEY.encode("utf-8")
    ):
        # A rejection used to leave no trace at all: 747 of them accumulated
        # over nine days, invisible on both sides, because the client swallows
        # a non-200 into a soft "problems" entry (DEV-620) and the server said
        # nothing. Name the caller and say WHICH failure it was — an absent
        # header is a client that never loaded its env, a mismatched one is a
        # rotation or a second runner answering the same port.
        # One compact line, because there may be hundreds: "absent" is a
        # caller that never loaded its key, a fingerprint that differs from the
        # expected one is two hosts disagreeing. The remedy belongs in the
        # client's own log, which fires once per fetch rather than per request.
        client = request.client
        logger.warning(
            "AUTH REJECTED %s %s from %s:%s — presented %s, expected %s",
            request.method, request.url.path,
            client.host if client else "?", client.port if client else "?",
            _key_fingerprint(x_runner_key or ""),
            _key_fingerprint(Config.API_KEY),
        )
        raise HTTPException(401, "invalid or missing runner key")


_SIGNING_STATUS: dict = {}
_SIGNING_CHECKED_AT = 0.0
_SIGNING_RECHECK_S = 3600


def _signing_status() -> dict:
    """The signing certificate's expiry, read at most once an hour."""
    global _SIGNING_STATUS, _SIGNING_CHECKED_AT
    if time.monotonic() - _SIGNING_CHECKED_AT > _SIGNING_RECHECK_S or not _SIGNING_STATUS:
        _SIGNING_STATUS = signing_certificate_status(
            Config.SIGNING_TEAM or None, Config.SIGNING_KEYCHAIN or None)
        _SIGNING_CHECKED_AT = time.monotonic()
    return _SIGNING_STATUS


@app.get("/health")
async def health() -> dict:
    """Unauthenticated liveness, plus warnings an operator must act on.

    The repo list moved behind auth (DEV-170): it leaked the operator's
    project codenames to anyone who could reach :5050. A warning names no
    team or certificate for the same reason. The runner is alive either way,
    so status stays "ok".
    """
    out: dict = {"status": "ok"}
    warning = signing_warning(_signing_status())
    if warning:
        out["warnings"] = [warning]
    return out


def _runner_commit() -> "tuple[str | None, bool | None]":
    """This checkout's HEAD and whether it is dirty, or (None, None).

    None is honest: a deployment need not be a git checkout, and a version
    that guesses is worse than one that abstains.
    """
    root = Path(__file__).resolve().parent.parent
    try:
        head = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10)
        if head.returncode != 0:
            return None, None
        status = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain"],
            capture_output=True, text=True, timeout=10)
        dirty = bool(status.stdout.strip()) if status.returncode == 0 else None
        return head.stdout.strip(), dirty
    except (OSError, subprocess.SubprocessError):
        return None, None


@app.get("/v1/version", dependencies=[Depends(verify_runner_key)])
def version() -> dict:
    """What code this runner is actually serving (DEV-805).

    `mac_runner/*` deploys on the Mac and nowhere else, so a fix merged on the
    orchestrator host is inert here until somebody pulls. That has bitten
    twice: DEV-705's timeout raise sat inert for a day while the record said it
    was fixed, and DEV-752's whole runner-side half had no way to be confirmed
    from the caller. Reporting the commit makes "is it live?" answerable
    instead of assumed.

    `timeouts` is here for the related trap: the effective budget is the
    MINIMUM of this table and the caller's, so a raise on one host alone does
    nothing. The caller compares them at dispatch and says so.

    The five capability keys added by DEV-998 (repos, frameworks, device_tests,
    busy, xcode) are what the caller chooses a runner by.

    A plain `def`, not `async def`: it may run `xcodebuild -version` (see
    capabilities.xcode_version), and that must not block the event loop —
    FastAPI serves a sync endpoint from its thread pool.
    """
    commit, dirty = _runner_commit()
    caps = capabilities.describe(
        Config.repos().keys(), DEFAULT_TIMEOUTS.keys(), Config.DEVICE_TESTS)
    return {
        "commit": commit,
        "dirty": dirty,
        "timeouts": dict(DEFAULT_TIMEOUTS),
        # DEV-1085: a checkout without git-lfs leaves pointers where content
        # belongs; this says whether this process can find it.
        "git_lfs": lfs.status(),
        **caps,
    }


@app.get("/v1/repos", dependencies=[Depends(verify_runner_key)])
async def list_repos() -> dict:
    """Registered repo names — authenticated (see health())."""
    return {"repos": sorted(Config.repos().keys())}


@app.post(
    "/v1/read_files",
    response_model=ReadFilesResponse,
    dependencies=[Depends(verify_runner_key)],
)
def read_files_endpoint(req: ReadFilesRequest) -> ReadFilesResponse:
    """Return file contents at *base_ref* so the implementer can edit rather
    than reinvent (DEV-492).

    Reads with `git show <ref>:<path>`, which resolves any path at any ref
    directly — no worktree, no checkout, no lifecycle to clean up. That matters
    because this runs on the dispatch path: a `worktree add`/`remove` pair per
    read would be far more expensive than the read itself.

    Per-file errors are returned in-band rather than raised. One unreadable
    path must not deny the implementer the other nine — a partial answer is
    strictly better than none, and the caller can see exactly what is missing.
    """
    repos = Config.repos()
    if req.repo not in repos:
        raise HTTPException(
            400,
            f"unknown repo '{req.repo}' — register it in {Config.REPOS_FILE}",
        )
    repo_path = repos[req.repo]
    if ref_err := _reject_unsafe_ref(req.base_ref):
        raise HTTPException(400, ref_err)

    # Fetch first (DEV-1084), then read every path at the one commit served,
    # so a push landing mid-request cannot split the answer across two trees.
    served = refresh.serve(repo_path, req.base_ref)
    read_at = served.sha or req.base_ref
    results: list[ReadFileResult] = []
    budget = READ_FILES_TOTAL_MAX_BYTES
    for rel in req.paths[:READ_FILES_MAX_PATHS]:
        err = _reject_unsafe_read_path(rel)
        if err:
            results.append(ReadFileResult(path=rel, error=err))
            continue
        proc = _git_show(repo_path, read_at, rel)
        if proc.returncode != 0:
            # git's own message names the ref and path; it is the most useful
            # thing to hand back ("path does not exist in <ref>"). stdout/stderr
            # are bytes here because the file itself may not be text.
            detail = proc.stderr.decode("utf-8", "replace").strip()
            results.append(ReadFileResult(
                path=rel, error=(detail or "git show failed")[:300],
            ))
            continue
        raw = proc.stdout
        if len(raw) > READ_FILES_PER_FILE_MAX_BYTES:
            results.append(ReadFileResult(
                path=rel,
                error=(f"file is {len(raw)} bytes, over the "
                       f"{READ_FILES_PER_FILE_MAX_BYTES}-byte per-file cap"),
            ))
            continue
        if len(raw) > budget:
            results.append(ReadFileResult(
                path=rel, error="total response budget exhausted"))
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            results.append(ReadFileResult(path=rel, error="not valid UTF-8"))
            continue
        budget -= len(raw)
        results.append(ReadFileResult(path=rel, content=text))

    found = sum(1 for r in results if r.content is not None)
    state = _state_from(served)
    logger.info("read_files: repo=%s ref=%s sha=%s requested=%d returned=%d",
                req.repo, req.base_ref, (state.local_sha or "?")[:12],
                len(req.paths), found)
    if state.in_sync is False:
        # Loud on purpose. This is the condition that cost run 39 a whole
        # campaign while every check reported success.
        logger.warning("read_files: STALE CLONE — %s", state.note)
    elif state.in_sync is None and state.local_sha:
        logger.info("read_files: repo=%s staleness unknown (%s)",
                    req.repo, state.note)
    return ReadFilesResponse(files=results, ref_state=state)


@app.post(
    "/v1/run_tests",
    response_model=RunTestsResponse,
    dependencies=[Depends(verify_runner_key)],
)
def run_tests_endpoint(req: RunTestsRequest) -> RunTestsResponse:
    # Counted only around the run itself, so `/v1/version`'s `busy` means
    # "dispatching" and not "a request happened to be open". The finally in
    # RunCounter.running keeps the count honest when _run_tests raises.
    with capabilities.RUNS.running():
        resp = _run_tests(req)
    resp.on_device = req.on_device
    return resp


def _run_tests(req: RunTestsRequest) -> RunTestsResponse:
    repos = Config.repos()
    if req.repo not in repos:
        raise HTTPException(
            400,
            f"unknown repo '{req.repo}' — register it in {Config.REPOS_FILE}",
        )
    repo_path = repos[req.repo]
    if ref_err := _reject_unsafe_ref(req.base_ref):
        raise HTTPException(400, ref_err)

    if req.framework not in DEFAULT_TIMEOUTS:
        raise HTTPException(400, f"unsupported framework: {req.framework}")

    timeout = req.timeout or DEFAULT_TIMEOUTS[req.framework]
    patch_dicts = [pf.model_dump() for pf in req.patch_files]
    # framework is passed positionally to build_cmd; leaving it in opts too
    # makes it a duplicate argument. on_device decides where the run happens,
    # not what the command says, so the builders never see it.
    opts = req.model_dump(exclude_none=True, exclude={"framework", "on_device"})

    # Device leg (DEV-850). Every refusal returns before anything runs, with
    # the marker the caller reads as "the device leg did not happen".
    if req.on_device:
        if req.framework != "xcodebuild_test":
            return _device_refusal(
                f"on_device needs framework xcodebuild_test, not {req.framework}")
        if not Config.DEVICE_TESTS:
            return _device_refusal(
                "device tests are disabled on this runner "
                "(CODING_MODEL_RUNNER_DEVICE_TESTS is off)")

    # VM containment (DEV-422): frameworks sandbox-exec cannot hold
    # (app-hosted XCTest, DEV-403) dispatch into a throwaway tart VM instead
    # of running unsandboxed on the host. CODING_MODEL_RUNNER_VM=0 is the
    # explicit fallback to the old warned host behavior. A device run cannot
    # use the VM at all: the guest cannot see a USB device.
    use_vm = (Config.SANDBOX and Config.VM and req.framework in VM_REQUIRED
              and not req.on_device)

    # Discover what this Mac can offer: a real signing identity in preference
    # to ad-hoc, and an attached physical device in preference to a simulator
    # (DEV-395/DEV-396). Anything the plan set explicitly is left alone.
    # Host-only: an attached device is unreachable from inside a VM, and the
    # guest signs ad-hoc so there is no identity to discover (DEV-421).
    device: Optional[str] = None
    if req.framework == "xcodebuild_test" and not use_vm:
        opts = resolve_environment(opts, team=Config.SIGNING_TEAM or None)
        if device := opts.pop("destination_device", None):
            logger.info("testing on attached device %s (%s)",
                        device, opts.get("destination"))
        if req.on_device:
            destination = str(opts.get("destination") or "")
            # Only an id= destination names hardware. Without one, xcodebuild
            # would quietly pick a simulator and report it as the device leg.
            if "id=" not in destination:
                return _device_refusal(
                    f"no physical device attached for destination "
                    f"{destination or '(none)'}")
            device = device or destination

    start = time.monotonic()
    if use_vm and (unavailable := vm.vm_available()):
        # An operator problem, not something the implementer can patch its
        # way out of (cf. the missing-toolchain path below) — and falling
        # back silently to an unconfined host run would defeat the point.
        logger.error("VM containment unavailable: %s", unavailable)
        return RunTestsResponse(
            passed=False,
            output=(f"[vm] VM containment is enabled for {req.framework} "
                    f"but unavailable: {unavailable}"),
            duration_sec=0.0,
            exit_code=None,
        )
    # DEV-1084: fetch, then build the commit served, by sha, so the response
    # names exactly what was tested. A run against history that has diverged
    # from the remote is refused: there is no commit it could rightly mean.
    served = refresh.serve(repo_path, req.base_ref)
    ref_state = _state_from(served).model_dump()
    if served.refuse or not served.sha:
        logger.error("spec %s: refusing to build %s@%s — %s", req.spec_id,
                     req.repo, req.base_ref, served.refuse)
        return RunTestsResponse(
            passed=False, output=RUNNER_REPO + str(served.refuse),
            duration_sec=0.0, exit_code=None, ref_state=ref_state)
    if served.note:
        logger.info("spec %s: %s", req.spec_id, served.note)
    # DEV-492: the worktree still holds base_ref when the patch is written, so
    # this is the only place a "modify" can be compared against what it replaced.
    overwrites: list[dict] = []
    try:
        with worktree(
            repo_path, served.sha, req.spec_id,
            Config.WORKTREE_ROOT, patch_dicts, overwrites=overwrites,
        ) as wt:
            # A patch written where the project does not look is compiled by
            # nobody, and the repo's own green tests then report the run as a
            # PASS (DEV-399). Catch that here, before spending a build on it.
            try:
                # Warnings cover the PARTIAL case — some files landed, some did
                # not. They ride the run's output rather than a new response
                # field, because output already reaches the reviewer and the
                # gate, and DEV-492's `overwrites` is already a signal nothing
                # consumes (DEV-526).
                integration_warnings = check_patch_integrated(
                    wt, patch_dicts, req.framework)
            except IntegrationError as e:
                logger.error("spec %s: patch not integrated — %s", req.spec_id, e)
                return RunTestsResponse(
                    passed=False,
                    output=f"[integration check] {e}",
                    exit_code=None,
                    duration_sec=round(time.monotonic() - start, 2),
                    overwrites=overwrites, ref_state=ref_state,
                )

            # In VM mode the command runs in the guest, so it must name guest
            # paths — the guest resolves and builds into its own throwaway
            # DerivedData, never the host's.
            derived_data = (Path(vm.GUEST_DERIVED_DATA) if use_vm
                            else Config.DERIVED_DATA)
            if use_vm and Config.VM_PACKAGE_CACHE:
                # Guest-side path only: the host keeps its own SwiftPM cache
                # where xcodebuild already expects it (DEV-721).
                opts["cloned_packages"] = vm.GUEST_PKG_CACHE
            try:
                cmd = build_cmd(req.framework, wt, derived_data,
                                confined=use_vm or _wraps(req.framework), **opts)
                resolve_cmd = build_resolve_cmd(
                    req.framework, wt, derived_data, **opts)
            except FrameworkError as e:
                raise HTTPException(400, str(e))
            if req.framework == "xcodebuild_test":
                # What the log leaves out: why a test failed (DEV-1239).
                cmd[2:2] = ["-resultBundlePath", failures.BUNDLE]
            if req.on_device:
                # Metal API validation in the test process: xcodebuild hands
                # TEST_RUNNER_-prefixed variables to the test runner with the
                # prefix stripped, so the tests see MTL_DEBUG_LAYER=1. Also set
                # in the environment by _run_on_host, which is the form
                # xcodebuild's man page documents.
                cmd.append(f"{MTL_VALIDATION_VAR}=1")

            if use_vm:
                logger.info(
                    "running %s for spec %s in an ephemeral VM "
                    "(image %s, timeout=%ds)",
                    req.framework, req.spec_id, Config.VM_IMAGE, timeout)
                exit_code, output = vm.run_tests_in_vm(
                    wt, resolve_cmd, cmd,
                    timeout=timeout,
                    resolve_timeout=resolve_budget(timeout),
                    min_test_budget=min(MIN_TEST_BUDGET, timeout),
                    warnings=integration_warnings,
                )
                passed = exit_code == 0
            else:
                passed, output, exit_code = _run_on_host(
                    req, wt, cmd, resolve_cmd, timeout,
                    on_device=req.on_device, device=device)
    except RepoStateError as e:
        logger.error("spec %s: %s", req.spec_id, e)
        return RunTestsResponse(
            passed=False, output=RUNNER_REPO + str(e),
            duration_sec=time.monotonic() - start,
            exit_code=None, ref_state=ref_state,
        )
    except WorkspaceError as e:
        return RunTestsResponse(
            passed=False,
            output=f"workspace error: {e}",
            duration_sec=time.monotonic() - start,
            exit_code=None, ref_state=ref_state,
        )

    duration = time.monotonic() - start
    logger.info("test result: %s in %.1fs (%d chars output)",
                "PASS" if passed else "FAIL", duration, len(output))
    # A real test failure runs to megabytes; a short one is an infrastructure
    # message (sync failed, ssh dropped, budget spent) that otherwise exists
    # only in the reply to the caller. Logging it here is the difference
    # between diagnosing the next one and guessing at its character count.
    if not passed and len(output) <= INFRA_OUTPUT_CHARS:
        logger.warning("short failure output: %s", output.strip())
    if integration_warnings:
        # First, not last: a 20k-char xcodebuild log buries a trailing note,
        # and this changes how the whole result should be read.
        output = "\n".join(integration_warnings) + "\n\n" + output
    if req.on_device and not passed:
        # Last, so the marker is the first thing in the output.
        output = _mark_device_unreachable(output, device or "?")
    for ow in overwrites:
        if ow.get("suspected_reconstruction"):
            logger.warning(
                "spec %s: %s was REPLACED, %d lines -> %d lines. A file the "
                "implementer never read is re-emitted from imagination "
                "(DEV-492); this shrink suggests reconstruction, not an edit.",
                req.spec_id, ow["path"], ow["old_lines"], ow["new_lines"])
    return RunTestsResponse(
        passed=passed, output=output.strip(),
        duration_sec=duration, exit_code=exit_code,
        overwrites=overwrites, ref_state=ref_state,
    )


def _run_on_host(req: RunTestsRequest, wt: Path, cmd: list[str],
                 resolve_cmd: "list[str] | None", timeout: int,
                 on_device: bool = False, device: Optional[str] = None,
                 ) -> "tuple[bool, str, Optional[int]]":
    """The pre-DEV-422 host execution path: resolve, maybe sandbox, run."""
    # Resolve SwiftPM dependencies BEFORE sandboxing (DEV-294).
    # SwiftPM sandboxes manifest evaluation itself and macOS cannot
    # nest sandboxes, so doing this inside our profile fails with
    # "sandbox_apply: Operation not permitted" every time. Only the
    # build/test step — the part that runs the LLM-authored patch —
    # needs our confinement, and it still gets it below.
    resolve_output = ""
    if resolve_cmd is not None:
        logger.info("resolving packages (unsandboxed): %s",
                    " ".join(resolve_cmd))
        budget = resolve_budget(timeout)
        try:
            rr = subprocess.run(
                resolve_cmd, cwd=wt, capture_output=True, text=True,
                timeout=budget,
            )
            if rr.returncode != 0:
                # Not fatal on its own: the build may still succeed from
                # a warm cache, and if it cannot, xcodebuild's own error
                # is more useful than anything we would synthesise here.
                # Kept so a resolution failure is visible in the output
                # rather than showing up as a mystifying build error.
                logger.warning("package resolution exited %d", rr.returncode)
                resolve_output = (
                    "[package resolution failed — the build may fail "
                    f"for this reason]\n{rr.stdout}\n{rr.stderr}\n\n")
        except subprocess.TimeoutExpired:
            # DEV-752: fatal, unlike a non-zero exit. A resolve that ran out of
            # time has not populated the cache, so the build that follows can
            # only fail slowly and report nothing; starting it spends the test
            # budget to reach a gate with no verdict. Exit code None marks this
            # as infrastructure, not a verdict on the code.
            logger.error("package resolution timed out after %ds — failing the "
                         "dispatch rather than starting a doomed test", budget)
            return False, (
                f"[resolve step exceeded its {budget}s budget — no test was "
                "run]\n\n" + vm.RESOLVE_TIMEOUT_GUIDANCE), None
        except FileNotFoundError:
            logger.error("%s not found on PATH", resolve_cmd[0])
            resolve_output = f"[{resolve_cmd[0]!r} not found on PATH]\n\n"

    # The patch being built is LLM-authored code; confine it
    # (DEV-126). The Linux orchestrator already sandboxes its runs —
    # unsandboxed Mac execution was the asymmetry. The exemption list
    # is per-framework: app-hosted XCTest cannot survive sandbox-exec
    # at all (DEV-403) — its containment is the VM (DEV-422), so reaching
    # this path with such a framework means the operator disabled it.
    run_kwargs: dict = {}
    if on_device:
        # No wrapper: app-hosted XCTest cannot run under sandbox-exec
        # (DEV-403), and the VM cannot reach the device. The human code review
        # that precedes every device request is the only containment.
        logger.warning(
            "spec %s: UNSANDBOXED device run on %s — model-written test code "
            "runs on this host with the runner user's access (DEV-850)",
            req.spec_id, device)
        run_kwargs["env"] = {**os.environ, MTL_VALIDATION_VAR: "1"}
    elif Config.SANDBOX and req.framework in VM_REQUIRED:
        logger.warning(
            "%s runs UNSANDBOXED on the host: sandbox-exec cannot contain "
            "app-hosted XCTest (DEV-403) and VM containment (DEV-422) is "
            "disabled via CODING_MODEL_RUNNER_VM=0 — re-enable it to "
            "confine LLM-authored code",
            req.framework,
        )
    elif _wraps(req.framework):
        cmd = wrap_sandbox(
            cmd, profile=Config.SANDBOX_PROFILE, worktree=wt,
            derived_data=Config.DERIVED_DATA,
            signing_keychain=Config.SIGNING_KEYCHAIN,
        )
    elif Config.SANDBOX:
        logger.warning(
            "sandbox requested but %s not found — running "
            "LLM-authored tests UNSANDBOXED", SANDBOX_EXEC,
        )

    logger.info("running %s in %s (timeout=%ds)", " ".join(cmd), wt, timeout)
    try:
        result = subprocess.run(
            cmd, cwd=wt, capture_output=True, text=True, timeout=timeout,
            **run_kwargs,
        )
        passed = result.returncode == 0
        output = resolve_output + (result.stdout or "") + "\n" + (result.stderr or "")
        exit_code: Optional[int] = result.returncode
        if not passed and failures.BUNDLE in cmd:
            if why := failures.why(lambda read: subprocess.run(
                    read, cwd=wt, capture_output=True, text=True,
                    timeout=failures.READ_TIMEOUT), str(wt)):
                output += f"\n{why}\n"
    except subprocess.TimeoutExpired as e:
        passed = False
        output = (
            f"Tests timed out after {timeout}s\n"
            f"{e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or '')}\n"
            f"{e.stderr.decode() if isinstance(e.stderr, bytes) else (e.stderr or '')}"
        )
        exit_code = None
    except FileNotFoundError:
        # Toolchain missing from PATH — an operator problem, not something
        # the implementer can patch its way out of. Log the PATH here; the
        # response only needs to name the binary.
        logger.error("%s not found on PATH=%s", cmd[0], os.environ.get("PATH", ""))
        passed = False
        output = (
            f"{cmd[0]!r} was not found on the runner's PATH. Install the "
            f"toolchain on the runner host, or fix PATH in the LaunchAgent plist."
        )
        exit_code = None
    return passed, output, exit_code


def unlock_signing_keychain() -> bool:
    """Unlock the signing keychain so headless codesign can reach the key.

    Keychains lock on every reboot. Without this, the first signed build
    after a restart fails at CodeSign with errSecInternalComponent — an error
    that names a missing certificate rather than the locked keychain
    (DEV-415/DEV-416). Failure is logged but not fatal: unsigned runs
    (CODE_SIGN_IDENTITY=-) don't need the keychain at all.
    """
    if not Config.SIGNING_KEYCHAIN:
        return True
    if not Config.SIGNING_KEYCHAIN_PASSWORD:
        logger.warning(
            "CODING_MODEL_RUNNER_SIGNING_KEYCHAIN is set but "
            "…_SIGNING_KEYCHAIN_PASSWORD is not — the keychain stays locked "
            "after a reboot and signed builds will fail with "
            "errSecInternalComponent until it is unlocked manually")
        return False
    proc = subprocess.run(
        ["security", "unlock-keychain",
         "-p", Config.SIGNING_KEYCHAIN_PASSWORD, Config.SIGNING_KEYCHAIN],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        logger.error("unlock of signing keychain %s failed: %s",
                     Config.SIGNING_KEYCHAIN, proc.stderr.strip())
        return False
    logger.info("signing keychain unlocked: %s", Config.SIGNING_KEYCHAIN)
    return True


def _log_signing_status() -> None:
    """Name the signing certificate's expiry at startup (DEV-977), loudly when
    it is inside the warning window or gone."""
    s = _signing_status()
    if s.get("state") == "ok":
        logger.info("signing certificate %s (team %s) valid until %s, %d days left",
                    s["sha1"], s["team"] or "any", s["not_after"], s["days_left"])
    elif s.get("state") == "unknown":
        logger.warning("signing certificate expiry could not be read (security/openssl)")
    else:
        logger.warning("SIGNING: %s (team %s%s)", signing_warning(s),
                       s.get("team") or "any",
                       f", certificate {s['sha1']}, notAfter {s['not_after']}"
                       if s.get("sha1") else "")


def main() -> None:
    import uvicorn

    if sys.platform != "darwin" and not Config.ALLOW_NON_DARWIN:
        logger.error(
            "mac_runner.server refuses to start on %s. This process IS the Mac "
            "in the pipeline's provenance model: it serves files from the Mac's "
            "clone and builds with the Mac's toolchain. On the Linux host it "
            "binds the same loopback port the Mac's reverse tunnel publishes "
            "there, so the orchestrator reads a Linux clone while every log "
            "line still says Mac runner (the DEV-674 / DEV-701 class of "
            "defect). If that is what you want — the runner-shim stopgap, for "
            "serving reads while the tunnel is down — set "
            "CODING_MODEL_RUNNER_ALLOW_NON_DARWIN=1 to declare it.",
            sys.platform,
        )
        sys.exit(1)

    if not Config.API_KEY and not Config.ALLOW_UNAUTH:
        logger.error(
            "CODING_MODEL_RUNNER_API_KEY is not set. All test-run endpoints would be "
            "unauthenticated. Set it in ~/.config/coding-model-runner/.env, or set "
            "CODING_MODEL_RUNNER_ALLOW_UNAUTH=1 to explicitly permit (dev only)."
        )
        sys.exit(1)

    Config.WORKTREE_ROOT.mkdir(parents=True, exist_ok=True)
    Config.DERIVED_DATA.mkdir(parents=True, exist_ok=True)
    unlock_signing_keychain()
    _log_signing_status()

    logger.info(
        "mac_runner listening on %s:%d — %d registered repos",
        Config.HOST, Config.PORT, len(Config.repos()),
    )
    uvicorn.run(
        "mac_runner.server:app",
        host=Config.HOST, port=Config.PORT,
        log_level="info", loop="asyncio",
    )


if __name__ == "__main__":
    main()
