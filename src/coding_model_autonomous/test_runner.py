"""Test execution for autonomous specs: sandboxing and dispatch.

Extracted verbatim from executor.py (DEV-152). This is the security-relevant
layer — bubblewrap + seccomp confinement of LLM-generated tests, and the
local-vs-mac-runner dispatch — and it was previously unreachable for unit
testing without importing the whole 2,300-line executor (and its import-time
load_dotenv/basicConfig). It no longer depends on executor at all.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

import requests
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Callable, Collection, Optional

from . import (
    checkout, ctest_run, languages, mac_pool, repository_checks, repository_copy, seccomp_filter,
    test_strength, type_check,
)
from .runner_pool import NO_ANSWER, Choice, Runner
from .workspace import (
    CONTAINED_DIR,
    scrub_escaping_symlinks,
)

# Mac-runner dispatch session only. Inference calls never touch this — they
# go through _http.post_chat_completion, which pools its own connections.
_SESSION = requests.Session()

logger = logging.getLogger("orchestrator.test_runner")


# ── Test runner ──────────────────────────────────────────────────────────────

def _sandbox_available() -> bool:
    """True if we can sandbox test execution with bubblewrap on this host."""
    return sys.platform.startswith("linux") and shutil.which("bwrap") is not None


def seccomp_preflight() -> "tuple[bool, str]":
    """(fully_sandboxed, detail) — for a LOUD one-time daemon-startup check.

    A missing libseccomp used to surface as one log line per test run,
    buried mid-spec: bwrap kept running but the kernel-CVE surface the
    filter targets (io_uring, userfaultfd, ptrace) was silently re-exposed
    (DEV-155). The daemon logs this prominently at startup and can be made
    to refuse via CODING_MODEL_REQUIRE_SECCOMP=1.
    """
    if not _sandbox_available():
        return False, ("bwrap (bubblewrap) not found — local test runs will "
                       "refuse unless CODING_MODEL_ALLOW_UNSANDBOXED_TESTS=1")
    fd = seccomp_filter.build_seccomp_bpf_fd()
    if fd is None:
        return False, ("libseccomp unavailable (install python3-seccomp) — "
                       "bwrap will run WITHOUT the kernel-syscall denylist")
    try:
        os.close(fd)
    except OSError:
        pass
    return True, "bwrap+seccomp"


# Mountpoint (inside the sandbox) where the Node toolchain is bound for the
# `node_test` framework. Must be TOP-LEVEL: the baseline binds mount /opt
# read-only, so bwrap cannot mkdir a bind target nested under it.
_SANDBOX_NODE_MOUNT = "/coding-model-node"


def _resolve_sandbox_node_root() -> Optional[Path]:
    """Locate a Node install root to bind into the sandbox for `node --test`.

    Prefers the explicit CODING_MODEL_SANDBOX_NODE_ROOT (required in practice:
    the orchestrator's systemd PATH usually has no Node, and nvm installs it
    under /home, which the sandbox masks with tmpfs). Falls back to the Node the
    orchestrator process itself can see on PATH. Returns None if no usable Node
    root is found — `node_test` then fails with a clear diagnostic.
    """
    explicit = os.getenv("CODING_MODEL_SANDBOX_NODE_ROOT", "").strip()
    if explicit:
        root = Path(explicit).expanduser()
        return root if (root / "bin" / "node").exists() else None
    node = shutil.which("node")
    if node:
        # <root>/bin/node  ->  <root>
        return Path(node).resolve().parent.parent
    return None


SANDBOX_NODE_ROOT = _resolve_sandbox_node_root()


def _resolv_conf_bind() -> list[str]:
    """bwrap args making DNS work in a `--share-net` sandbox.

    `/etc` is bound read-only, which looks like it should be enough — but on
    systemd-resolved hosts (Ubuntu/Debian default) `/etc/resolv.conf` is a
    SYMLINK into `/run/systemd/resolve/`, and `/run` is not bound. The link
    therefore dangles inside the sandbox, every lookup fails with EAI_AGAIN,
    and npm hangs retrying until it hits the install timeout with no output at
    all — a silent, very confusing failure (DEV-104).

    The fix is to bind the symlink's TARGET at its own path, so the link that
    `/etc` already provides resolves. Binding over `/etc/resolv.conf` directly
    does NOT work: bwrap cannot create a mount point on a dangling symlink and
    aborts with "Can't create file at /etc/resolv.conf".

    The stub resolver it points at (127.0.0.53) is reachable because
    `--share-net` keeps the host's network namespace, loopback included.
    """
    src = Path("/etc/resolv.conf")
    try:
        real = src.resolve()
    except OSError:
        return []
    if real == src or not real.exists():
        # A plain file: already covered by the read-only /etc bind.
        return []
    return ["--ro-bind-try", str(real), str(real)]


def _wrap_in_sandbox(
    cmd: list[str],
    spec_dir: Path,
    seccomp_fd: Optional[int] = None,
    *,
    share_net: bool = False,
    extra_binds: Optional[list[str]] = None,
) -> list[str]:
    """Wrap `cmd` in a bubblewrap sandbox.

    The sandbox denies the LLM-generated tests access to anything outside the
    spec workspace:

      - `--unshare-all` creates fresh user/ipc/pid/uts/cgroup/net namespaces,
        so the tests cannot see host processes and have no network (not even
        loopback).
      - `/home` and `/root` are masked with tmpfs so secrets (`.env`, `.ssh`,
        API tokens, browser profiles, etc.) are invisible.
      - `/usr`, `/etc`, `/bin`, `/lib*`, `/opt` are bound read-only so Python
        and pytest can still import system libraries.
      - The venv holding the running Python + pytest is bound read-only.
      - `spec_dir` is bound read-write so pytest can create `.pytest_cache`
        and tests can write their own fixtures.
      - `--clearenv` strips inherited env vars — tests see a minimal,
            predictable environment.
      - When *seccomp_fd* is provided, bwrap loads a libseccomp BPF denylist
        from that fd just before exec(), blocking ~50 dangerous syscalls
        (mount/unshare/setns, ptrace, bpf, io_uring, kexec, keyctl, time
        manipulation, etc.). See ``seccomp_filter.DENYLIST``.

    Tests that legitimately need network or host access won't work under this
    sandbox; set CODING_MODEL_ALLOW_UNSANDBOXED_TESTS=1 to opt out at your own risk.

    *share_net* re-shares ONLY the network namespace (bwrap's `--share-net`,
    which is defined exactly as a modifier to `--unshare-all`). It exists for
    one caller — the dependency-install phase of `_provision_node_modules`
    (DEV-104), which has to reach the npm registry. Every other confinement
    stays in force for that phase: `/home` and `/root` are still tmpfs-masked,
    so `~/.npmrc` (and the auth tokens in it), `~/.ssh` and `.env` files remain
    invisible, and only *spec_dir* is writable. TEST execution never sets it —
    a test that could reach the network could exfiltrate whatever it read.

    *extra_binds* are raw bwrap arguments spliced in before the *spec_dir*
    bind, for the optional persistent npm cache (see _npm_cache_args).
    """
    # Walk up from sys.executable WITHOUT resolving symlinks — venv pythons
    # are typically a symlink chain (`venv/bin/python -> python3 -> /usr/bin/python3`)
    # and .resolve() follows it all the way to /usr, so `--ro-bind /usr /usr`
    # would replace the venv bind and `sys.executable`'s own path would be
    # invisible inside the sandbox.
    venv_root = Path(sys.executable).absolute().parent.parent
    spec_abs = spec_dir.resolve()

    # Optionally bind a Node toolchain into the sandbox so `node_test` specs can
    # run `node --test`. The bind SOURCE is resolved on the host here, before
    # the `/home` tmpfs mask is applied inside the sandbox, so an nvm path under
    # /home works as the source. The mountpoint is top-level (see
    # _SANDBOX_NODE_MOUNT) and prepended to PATH.
    node_bind: list[str] = []
    sandbox_path = "/usr/local/bin:/usr/bin:/bin"
    if SANDBOX_NODE_ROOT is not None:
        node_bin = SANDBOX_NODE_ROOT / "bin"
        if str(node_bin) in ("/usr/bin", "/usr/local/bin", "/bin"):
            # System Node already lives on a bound, on-PATH directory.
            pass
        else:
            node_bind = ["--ro-bind", str(SANDBOX_NODE_ROOT), _SANDBOX_NODE_MOUNT]
            sandbox_path = f"{_SANDBOX_NODE_MOUNT}/bin:{sandbox_path}"

    args = [
        "bwrap",
        "--die-with-parent",
        "--new-session",
        "--unshare-all",
        "--clearenv",
        "--setenv", "PATH", sandbox_path,
        "--setenv", "HOME", "/tmp",
        "--setenv", "LANG", "C.UTF-8",
        "--setenv", "PYTHONUNBUFFERED", "1",
        "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
        # Deterministic, parseable output. Both jest and vitest colourise and
        # animate when they think they're on a TTY, and the ANSI escapes land
        # in the middle of the very summary lines the structural guard matches
        # (orchestrator_daemon._validate_test_output_structure). They honour
        # these two vars regardless of TTY detection.
        "--setenv", "CI", "true",
        "--setenv", "NO_COLOR", "1",
        # Baseline filesystem — read-only
        "--ro-bind", "/usr", "/usr",
        "--ro-bind-try", "/lib", "/lib",
        "--ro-bind-try", "/lib64", "/lib64",
        "--ro-bind-try", "/lib32", "/lib32",
        "--ro-bind-try", "/bin", "/bin",
        "--ro-bind-try", "/sbin", "/sbin",
        "--ro-bind-try", "/etc", "/etc",
        "--ro-bind-try", "/opt", "/opt",
        # Fresh kernel interfaces and writable tmp
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
        "--tmpfs", "/var/tmp",
        # Hide every user home, then re-expose just what we need
        "--tmpfs", "/home",
        "--tmpfs", "/root",
        "--ro-bind", str(venv_root), str(venv_root),
        *node_bind,
        *(extra_binds or []),
        "--bind", str(spec_abs), str(spec_abs),
        "--chdir", str(spec_abs),
    ]
    # `--share-net` is only meaningful after `--unshare-all`, which is why it
    # is appended here rather than swapped in above.
    if share_net:
        args.append("--share-net")
        args.extend(_resolv_conf_bind())
    if seccomp_fd is not None:
        args.extend(["--seccomp", str(seccomp_fd)])
    args.append("--")
    args.extend(cmd)
    return args


# Per-framework default timeouts (seconds). Swift/Xcode builds are slow,
# especially cold, so their defaults are generous.
#
# DEV-705, 2026-09-18: THIS TABLE AND mac_runner/frameworks.py MUST AGREE for any
# framework in both. The effective budget is the MINIMUM of the two, because this
# side abandons the dispatch while the runner is still working, so a raise on one
# host alone does nothing. DEV-705 raised xcodebuild_test to 1200 in
# mac_runner/frameworks.py and not here, and the raise was inert for a day — run
# 42 dispatched at 900s while the Mac was prepared to allow 1200s. The record said
# the problem was fixed, which is worse than it being open.
#
# The value itself is the runner's reasoning: the VM path spends the budget on
# boot, worktree sync and package resolution before the test starts, and a resolve
# that times out alone costs its whole budget — one run reached 823.4s of overhead,
# 77s short of the old 900s ceiling, so a passing test was seconds away from being
# reported as a timeout.
#
# DEV-752 considered raising this and did not: the Mac's phase timings showed run
# 44 was a starved host, not a slow resolve, and a bigger ceiling only lets a
# starved run burn longer before reporting. The runner now refuses rather than
# starting a doomed test (server.resolve_budget, MIN_TEST_BUDGET).
#
# test_timeouts_agree_across_hosts pins the two tables together.
DEFAULT_TIMEOUTS: dict[str, int] = {
    "pytest": 120,
    "python": 120,
    "jest": 180,
    "vitest": 180,
    "node_test": 120,
    # The whole project is built from nothing for every run.
    "ctest": 300,
    "swift_test": 300,
    "xcodebuild_test": 1200,
}

# Frameworks whose tests import from `node_modules`, so the spec needs a
# dependency-install phase before they can run (DEV-104). `node_test` is
# deliberately NOT here: DEV-103's zero-dependency path must never reach the
# network, and keeping it out is what guarantees that.
NODE_MODULES_FRAMEWORKS: frozenset[str] = frozenset({"jest", "vitest"})

# Budget for `npm ci`/`npm install`. Separate from the test timeout: a cold
# React install fetches a few hundred MB and would otherwise eat the budget
# the tests themselves need.
PYTHON_FRAMEWORKS: frozenset[str] = frozenset({"pytest", "python"})
LOCAL_FRAMEWORKS: frozenset[str] = NODE_MODULES_FRAMEWORKS | PYTHON_FRAMEWORKS | {"node_test", "ctest"}
NODE_TEST_FILE_RE = re.compile(r"\.test\.(?:js|mjs|cjs)$")
NPM_INSTALL_TIMEOUT = int(os.getenv("CODING_MODEL_NPM_INSTALL_TIMEOUT", "300"))

KNOWN_FRAMEWORKS: frozenset[str] = frozenset(DEFAULT_TIMEOUTS) | {"none"}

# Names an LLM planner reaches for when asked to test Apple code. None of these
# are dispatch keys, and an unmapped one silently became a local pytest run
# (DEV-392), so map them onto the real Mac-runner frameworks. `xctest` means the
# XCTest bundle of an Xcode scheme, which is xcodebuild_test. The same goes for
# C++: whichever library its tests use, ctest is what runs them.
_FRAMEWORK_ALIASES: dict[str, str] = {
    "xctest": "xcodebuild_test",
    "xcode": "xcodebuild_test",
    "xcodebuild": "xcodebuild_test",
    "swift": "swift_test",
    "swiftpm": "swift_test",
    "swift-testing": "swift_test",
    "cmake": "ctest",
    "catch2": "ctest",
    "doctest": "ctest",
    "googletest": "ctest",
    "gtest": "ctest",
}

MAC_RUNNER_URL = os.getenv("MAC_RUNNER_URL", "http://127.0.0.1:5050")
MAC_RUNNER_API_KEY = os.getenv("MAC_RUNNER_API_KEY", "")
# Seconds the HTTP call to the runner may run past the test timeout. The
# default covers the runner's default resolve ceiling
# (CODING_MODEL_RUNNER_RESOLVE_TIMEOUT, 300s) plus a minute to sync the
# worktree and package the response.
MAC_RUNNER_HTTP_HEADROOM = int(os.getenv("MAC_RUNNER_HTTP_HEADROOM", "360"))

# Relative paths inside spec_dir that should never be shipped to the Mac
# runner as patch content (they're not part of the LLM's diff).
# retry_history holds a full snapshot of every prior attempt
# (_snapshot_retry): shipping it made mac-runner patch payloads grow
# linearly with retries and materialized N stale copies of every source
# file in the git worktree — duplicate-source compilation in glob-based
# SPM targets (DEV-196).
_SPEC_SKIP_PATTERNS = (".pytest_cache", "__pycache__", ".DS_Store",
                       "test_output.txt", "retry_history",
                       # Specs from before DEV-1225 kept their test tree here.
                       ".repo_overlay",
                       # DEV-738: a contained colliding artifact is kept for
                       # inspection and must participate in no run. Skipping
                       # it here is what makes that true for every framework
                       # at once, rather than per-language in the ledger.
                       CONTAINED_DIR)


# Cap on captured output. Without this, a runaway test that prints a
# tight loop of MB/s straight to stdout buffers everything in memory
# and OOMs the orchestrator. 4 MiB is plenty for real test traces.
MAX_OUTPUT_BYTES = 4 * 1024 * 1024


def _truncate(s: str) -> str:
    b = s.encode("utf-8", errors="replace")
    if len(b) <= MAX_OUTPUT_BYTES:
        return s
    return (
        b[: MAX_OUTPUT_BYTES // 2].decode("utf-8", errors="replace")
        + f"\n... [truncated {len(b) - MAX_OUTPUT_BYTES} bytes of output] ...\n"
        + b[-MAX_OUTPUT_BYTES // 2 :].decode("utf-8", errors="replace")
    )


# Prefix that gives a test process, and everything it starts, the highest
# out-of-memory score before running it. The kernel picks its victim largely by
# size, and llama-server is by far the largest process on the host, so a test
# that eats memory used to get the model server killed instead of itself
# (DEV-920). A process may always raise its own score; if the write fails the
# command runs anyway.
_OOM_FIRST = ["/bin/sh", "-c",
              '{ echo 1000 > /proc/self/oom_score_adj; } 2>/dev/null; exec "$@"',
              "sh"]


class _BoundedCapture:
    """Drain a pipe on a thread, keeping at most MAX_OUTPUT_BYTES of it.

    `communicate()` holds everything a process prints until it exits, and only
    then was the output cut to the cap: an LLM-written test printing in a loop
    for its whole timeout held gigabytes first (DEV-920). This keeps the first
    half of the cap and the most recent half as the bytes arrive, counts the
    rest, and renders the same shape `_truncate` does.
    """

    _HALF = MAX_OUTPUT_BYTES // 2

    def __init__(self, pipe) -> None:
        self._pipe = pipe
        self._head = bytearray()
        self._tail = bytearray()
        self._total = 0
        self._thread = threading.Thread(target=self._drain, daemon=True,
                                        name="test-output")
        self._thread.start()

    def _drain(self) -> None:
        try:
            while True:
                chunk = self._pipe.read1(65536)
                if not chunk:
                    return
                self._total += len(chunk)
                room = self._HALF - len(self._head)
                if room > 0:
                    self._head += chunk[:room]
                    chunk = chunk[room:]
                if chunk:
                    self._tail += chunk
                    if len(self._tail) > 2 * self._HALF:
                        del self._tail[:len(self._tail) - self._HALF]
        except (OSError, ValueError):
            return  # the pipe was closed under us; what was read stands

    def join(self, timeout: float) -> bool:
        """Wait for end-of-file; False when the pipe is still open."""
        self._thread.join(max(0.0, timeout))
        return not self._thread.is_alive()

    def text(self) -> str:
        tail = bytes(self._tail[-self._HALF:])
        kept = len(self._head) + len(tail)
        head = self._head.decode("utf-8", errors="replace")
        if self._total <= kept:
            return head + tail.decode("utf-8", errors="replace")
        return (head
                + f"\n... [truncated {self._total - kept} bytes of output] ...\n"
                + tail.decode("utf-8", errors="replace"))


def _run_confined(
    raw_cmd: list[str],
    spec_dir: Path,
    timeout: int,
    *,
    what: str,
    share_net: bool = False,
    extra_binds: Optional[list[str]] = None,
    extra_env: Optional[dict[str, str]] = None,
) -> tuple[bool, str]:
    """Run *raw_cmd* confined (see _run_confined_unscrubbed), then remove every
    symlink the run left in spec_dir that points outside it.

    spec_dir is the one host directory the sandbox can write, and host code
    snapshots, cleans, overlays and writes it afterwards. A link planted there
    by model-written code would steer those host writes anywhere (DEV-1003:
    ~/.bashrc, the live repository). Scrubbed on every exit path; the sandbox
    is --unshare-all with --die-with-parent, so nothing it started is left
    running to plant another.
    """
    try:
        return _run_confined_unscrubbed(
            raw_cmd, spec_dir, timeout, what=what, share_net=share_net,
            extra_binds=extra_binds, extra_env=extra_env)
    finally:
        scrub_escaping_symlinks(spec_dir)


def _run_confined_unscrubbed(
    raw_cmd: list[str],
    spec_dir: Path,
    timeout: int,
    *,
    what: str,
    share_net: bool = False,
    extra_binds: Optional[list[str]] = None,
    extra_env: Optional[dict[str, str]] = None,
) -> tuple[bool, str]:
    """Run *raw_cmd* under bwrap+seccomp; return (exited_zero, combined_output).

    Extracted from _run_local_tests (DEV-104) so the dependency-install phase
    gets the identical confinement and process handling — the killpg-on-timeout
    and output cap below matter at least as much for `npm install`, which
    happily spawns a tree of children and can emit unbounded progress output.

    *share_net* is forwarded to _wrap_in_sandbox; only the install phase sets
    it. *what* names the activity for logs and the bwrap-missing diagnostic.

    *extra_env* vars reach the child in BOTH confinement modes: as `--setenv`
    bwrap args under the sandbox (which `--clearenv`s everything else), and
    merged over os.environ on the unsandboxed opt-out path (DEV-626).
    """
    allow_unsandboxed = os.getenv("CODING_MODEL_ALLOW_UNSANDBOXED_TESTS", "").lower() in ("1", "true", "yes")

    # The env var takes priority over bwrap detection: if the user explicitly
    # opted out, honor it — even when bwrap is installed but broken (e.g.
    # AppArmor restricting unprivileged user namespaces, which silently
    # makes every bwrap invocation fail with "Operation not permitted"
    # before pytest gets a chance to run).
    bpf_fd: Optional[int] = None
    if allow_unsandboxed:
        cmd = raw_cmd
        sandbox_mode = "UNSANDBOXED (CODING_MODEL_ALLOW_UNSANDBOXED_TESTS=1)"
        logger.warning(
            "running LLM-generated %s WITHOUT a sandbox — it has full "
            "access to this user's environment", what
        )
    elif _sandbox_available():
        bpf_fd = seccomp_filter.build_seccomp_bpf_fd()
        sandbox_extra = list(extra_binds or [])
        for key, value in (extra_env or {}).items():
            sandbox_extra += ["--setenv", key, value]
        cmd = _wrap_in_sandbox(raw_cmd, spec_dir, seccomp_fd=bpf_fd,
                               share_net=share_net,
                               extra_binds=sandbox_extra or None)
        if bpf_fd is None:
            sandbox_mode = "bwrap (no seccomp — libseccomp unavailable)"
            logger.warning(
                "seccomp filter unavailable; bwrap will run without --seccomp. "
                "Install python3-seccomp on the host to enable kernel-syscall "
                "filtering for LLM-generated tests."
            )
        else:
            sandbox_mode = "bwrap+seccomp"
        if share_net:
            sandbox_mode += " +net"
    else:
        msg = (
            f"Refusing to run LLM-generated {what}: bwrap (bubblewrap) is not "
            "available and CODING_MODEL_ALLOW_UNSANDBOXED_TESTS is not set. Install "
            "bubblewrap (e.g. `apt install bubblewrap` on Debian/Ubuntu) on "
            "the Linux server, or set CODING_MODEL_ALLOW_UNSANDBOXED_TESTS=1 to opt "
            "out (not recommended — tests run with the orchestrator's own "
            "privileges)."
        )
        logger.error(msg)
        return False, msg

    logger.info("running %s via %s: %s (timeout=%ds)",
                what, sandbox_mode, " ".join(raw_cmd), timeout)

    try:
        # Popen + communicate instead of subprocess.run: run()'s timeout
        # kills only the DIRECT child, then blocks draining stdout — an
        # LLM-written test that spawned a background process leaves an
        # orphan holding the pipe, and the drain hangs the tick thread
        # forever with no heartbeat (DEV-155). Own session + killpg takes
        # the whole group down, after which the drain returns immediately.
        proc = subprocess.Popen(
            _OOM_FIRST + cmd, cwd=spec_dir,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True,
            pass_fds=(bpf_fd,) if bpf_fd is not None else (),
            env={**os.environ, **extra_env} if allow_unsandboxed and extra_env else None,
        )
        # Output is drained as it arrives, into a bounded buffer (DEV-920).
        out_cap, err_cap = _BoundedCapture(proc.stdout), _BoundedCapture(proc.stderr)
        deadline = time.monotonic() + timeout
        try:
            proc.wait(timeout=timeout)
            # As communicate() did, wait for the pipes to close as well: a
            # background process the test left behind still holds them, and a
            # run that outlives its budget that way is a timeout.
            finished = all([out_cap.join(deadline - time.monotonic()),
                            err_cap.join(deadline - time.monotonic())])
        except subprocess.TimeoutExpired:
            finished = False
        if finished:
            output = out_cap.text() + "\n" + err_cap.text()
            ok = proc.returncode == 0
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                proc.kill()
            # Group is dead; the drains return. Surface partial output so
            # the reviewer can diagnose the hang. Bounded: a process that
            # escaped the group can still hold a pipe open.
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
            out_cap.join(10)
            err_cap.join(10)
            output = (
                f"{what} timed out after {timeout}s\n"
                f"--- partial stdout ---\n{out_cap.text()}\n"
                f"--- partial stderr ---\n{err_cap.text()}"
            )
            ok = False
    except Exception as e:
        output = f"Test runner failed running {what}: {type(e).__name__}: {e}"
        ok = False
    finally:
        if bpf_fd is not None:
            try:
                os.close(bpf_fd)
            except OSError:
                pass

    return ok, output.strip()


def _npm_cache_args(spec_dir: Path) -> tuple[list[str], list[str]]:
    """(bwrap binds, npm flags) for the install phase's package cache.

    By default the cache lives under HOME=/tmp, which is a tmpfs inside the
    sandbox — so every spec re-downloads its dependency tree from scratch and
    nothing survives to be tampered with between runs. Setting
    CODING_MODEL_NPM_CACHE_DIR binds a persistent host directory instead,
    which turns a cold multi-minute React install into a warm one. That is a
    deliberate trade: the cache is then shared mutable state across specs.
    npm still verifies every entry against its integrity hash on read, and
    `--ignore-scripts` means cached content cannot execute at install time,
    so a poisoned entry would have to survive as ordinary imported code —
    which is exactly the position we are already in with LLM-authored tests.
    """
    raw = os.getenv("CODING_MODEL_NPM_CACHE_DIR", "").strip()
    if not raw:
        return [], []
    cache = Path(raw).expanduser()
    try:
        cache.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        logger.warning("CODING_MODEL_NPM_CACHE_DIR=%s is unusable (%s) — "
                       "falling back to an ephemeral in-sandbox cache", cache, e)
        return [], []
    return ["--bind", str(cache), str(cache)], ["--cache", str(cache)]


def _provision_node_modules(spec_dir: Path) -> tuple[bool, str]:
    """Install a jest/vitest spec's dependencies in a network-gated sandbox.

    DEV-104. This is the ONLY phase of the pipeline that is allowed to reach
    the network, and it is confined on every other axis: `/home` and `/root`
    are tmpfs-masked (so the operator's `~/.npmrc` registry tokens, `~/.ssh`
    and `.env` files are not visible to it), only *spec_dir* is writable, and
    the same seccomp denylist applies.

    `--ignore-scripts` is passed UNCONDITIONALLY and has no override. npm
    lifecycle hooks (preinstall/install/postinstall/prepare) are arbitrary
    code execution by whatever the LLM happened to name in `package.json` —
    the precise thing this sandbox exists to prevent — and they run at install
    time, when we are still holding the network open. A CLI flag also
    outranks a project-local `.npmrc`, so a spec cannot re-enable them by
    writing `ignore-scripts=false` next to its `package.json`. The cost is
    packages with native build steps (node-gyp); React, jest, vitest, jsdom
    and Testing Library are all pure JS and unaffected.

    Returns (ok, output). A no-op success when the spec has no package.json.
    """
    if not (spec_dir / "package.json").is_file():
        # Nothing declared. Let the runner proceed — the framework's own
        # "cannot find module" error is a better diagnostic than anything
        # we would invent here.
        return True, ""

    cache_binds, cache_flags = _npm_cache_args(spec_dir)

    # `npm ci` is the pinned, reproducible path, but it hard-fails when the
    # lockfile disagrees with package.json — which is the normal outcome when
    # a model hand-writes both. Planner guidance tells specs not to author a
    # lockfile; when one is absent we resolve fresh instead.
    has_lock = (spec_dir / "package-lock.json").is_file()
    raw_cmd = [
        "npm", "ci" if has_lock else "install",
        "--ignore-scripts",
        "--no-audit", "--no-fund",
        "--loglevel", "warn",
        *cache_flags,
    ]

    ok, output = _run_confined(
        raw_cmd, spec_dir, NPM_INSTALL_TIMEOUT,
        what="dependency install", share_net=True, extra_binds=cache_binds,
    )
    if not ok:
        return False, (
            f"Dependency install failed (`{' '.join(raw_cmd)}`). Tests cannot "
            f"run without node_modules. Note that install scripts are disabled "
            f"and the sandbox has no access to anything outside the spec "
            f"directory.\n\n{output}"
        )
    logger.info("provisioned node_modules for %s", spec_dir.name)
    return True, output


_SERVER_REPO_ROOT = Path(__file__).resolve().parents[2]
# The name a spec's `test_strategy.repo` and the Mac runner's repos.yml know this
# repository by. Not the name of the folder the code runs from: the services run
# from a deployed copy in a folder called `app`, and a self-target spec has to be
# recognised there too (DEV-1154).
SELF_REPO_NAME = "coding-model-server"


def repository_source(repo: Optional[str], *, fetch: bool = False) -> Optional[str]:
    """The git directory on this host that *repo*'s checkouts are made from:
    its local delivery remote, or the pipeline's copy of a remote one, brought
    up to date first with *fetch* (checkout.source_of). This repository has one
    without a remote as well, the one the code runs from."""
    source = checkout.source_of(repo, fetch)
    if source is None and _is_self_target_repo(repo or ""):
        return str(_SERVER_REPO_ROOT / ".git")
    return source


def tested_repository(repo: Optional[str], framework: Optional[str]) -> Optional[str]:
    """The git directory a *framework* run of *repo* is tested against on this
    host, or None when its tests run somewhere else.

    A run on this host that names a repository on this host is made in a
    checkout of its local delivery remote (checkout.py). The files
    a role is shown must come from that same place: shown from the Mac runner's
    clone instead, an anchored edit lands on whatever commit that clone was
    last pulled to, and the written file silently drops everything merged
    since while the suite stays green (DEV-1066).
    """
    if not repo or not tests_on_this_host(framework):
        return None
    return repository_source(repo)


def lives_elsewhere(repo: str) -> bool:
    """Whether the repository's delivery remote is reached over the network."""
    from . import delivery          # delivery does not import this module
    return repository_copy.is_address(delivery.delivery_remotes().get(repo) or "")


def tests_on_this_host(framework: Optional[str]) -> bool:
    return framework in LOCAL_FRAMEWORKS


# DEV-1084: which commit the Mac runner built, as a line at the top of the output.
RUNNER_REF_MARKER = "[runner ref]"
_RUNNER_REF_RE = re.compile(
    re.escape(RUNNER_REF_MARKER)
    + r" ref=(?P<ref>\S+) sha=(?P<sha>\S+) in_sync=(?P<in_sync>\w+)"
    r" pinned=(?P<pinned>[01])(?: runner=(?P<runner>\S+))?")
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")


@dataclass
class RunnerRef:
    """Which commit a Mac runner dispatch built (DEV-1084)."""
    ref: str             # the base_ref the spec named
    sha: str             # the commit built, or "unknown" from an older runner
    in_sync: Optional[bool]
    pinned: bool         # dispatched by the sha the spec's context was read at
    runner: str = ""     # which Mac of a pool; empty when there is only one

    def header(self) -> str:
        sync = {True: "true", False: "false", None: "unknown"}[self.in_sync]
        return (f"{RUNNER_REF_MARKER} ref={self.ref} sha={self.sha} "
                f"in_sync={sync} pinned={int(self.pinned)}"
                + (f" runner={self.runner}" if self.runner else ""))

    def payload(self) -> dict:
        return {"runner_ref": self.ref, "runner_sha": self.sha,
                "runner_in_sync": self.in_sync, "runner_pinned": self.pinned,
                **({"runner": self.runner} if self.runner else {})}


def parse_runner_ref(output: str) -> Optional[RunnerRef]:
    """The runner-ref header line of a test output, or None when there is none."""
    m = _RUNNER_REF_RE.search(output or "")
    if m is None:
        return None
    in_sync = {"true": True, "false": False}.get(m.group("in_sync"))
    return RunnerRef(m.group("ref"), m.group("sha"), in_sync, m.group("pinned") == "1",
                     m.group("runner") or "")


def pinned_base_ref(spec_dir: Path, repo: str, base_ref: str, *,
                    source: str = "runner") -> Optional[str]:
    """The commit this spec's context was read at, when a test run should use it.

    DEV-701's hazard, kept closed now that the runner fetches (DEV-1084): if
    `main` moves while a spec is in flight, a dispatch by name would test the
    attempt on a tree its agents never saw. The context records the commit the
    runner served; a dispatch for the same repo and ref is pinned to it. Read
    from context.json directly: context imports this module.
    """
    try:
        data = json.loads((spec_dir / "context.json").read_text())
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("repo") != repo \
            or data.get("base_ref") != base_ref:
        return None
    state = data.get("ref_state") or {}
    sha = state.get("local_sha")
    # Only a read served by *source* names a commit the tests' own repository
    # holds: the runner's clone, or the delivery repository for a checkout on
    # this host. One from a diverged or ahead clone is not one to lock in.
    if state.get("source") != source or state.get("in_sync") is False \
            or not isinstance(sha, str) or not _SHA40_RE.match(sha):
        return None
    return sha


def _type_callable(tree: Path, sha: str,
                   source: str) -> Callable[[], tuple[bool, str]]:
    """Runs the repository's own TypeScript compiler in *tree*.

    Confined like every other run here and never with a network: the packages
    it reads were installed before the tests started.
    """
    def run(cmd: list[str], folder: Path) -> tuple[bool, str]:
        return _run_confined(cmd, folder, type_check.TIMEOUT, what="type check")

    return lambda: type_check.check(tree, source, sha, run)


def _check_run(checks: list[str], source: str,
               ) -> Callable[[Path, str], tuple[bool, str]]:
    """(folder, commit) -> what the repository's own checks say of that folder.

    Confined like every other run here and never with a network: whatever a
    check reads was installed before the tests ran.
    """
    def run(cmd: list[str], folder: Path) -> tuple[bool, str]:
        return _run_confined(cmd, folder, repository_checks.TIMEOUT, what="check",
                             extra_env=checkout.environment(folder))

    return lambda tree, sha: repository_checks.run_checks(tree, source, sha, checks, run)


def _run_local_tests(spec_dir: Path, framework: str, timeout: int,
                     repo: Optional[str] = None, base_ref: Optional[str] = None,
                     protected_paths=None,
                     checks: Optional[list[str]] = None) -> tuple[bool, str]:
    """Run pytest/jest/vitest/node_test/ctest locally (bwrap sandbox on Linux).

    A spec for a repository on this host is tested in a checkout of it
    (checkout.py); any other with its own files only. LLM-generated test code
    runs inside a bubblewrap sandbox by default. If bwrap is unavailable, the
    test run fails with a clear diagnostic unless
    CODING_MODEL_ALLOW_UNSANDBOXED_TESTS is explicitly set.
    """
    source = repository_source(repo)
    if not repo or source is None:
        return _run_in(spec_dir, framework, timeout)
    ref = pinned_base_ref(spec_dir, repo, base_ref or "HEAD", source="delivery") or base_ref
    if framework in PYTHON_FRAMEWORKS:
        return checkout.run_python_tests(
            spec_dir, repo, source, ref, protected_paths, timeout,
            lambda cmd, tree, limit, env: _run_confined(
                cmd, tree, limit, what="tests", extra_env=env),
            then=_check_run(checks, source) if checks else None)
    with checkout.for_spec(spec_dir, repo, source, ref, protected_paths) as made:
        if made.tree is None:
            return False, made.header
        folders = {Path(f).parent for f in made.written.files if NODE_TEST_FILE_RE.search(f)}
        types: Optional[Callable[[], tuple[bool, str]]] = None
        if framework in NODE_MODULES_FRAMEWORKS:
            types = _type_callable(made.tree, made.sha, source)
        passed, output = _run_in(made.tree, framework, timeout, test_folders=folders,
                                 types=types)
        if passed and checks:
            # The tests are green, so what the repository's own checks say of
            # this tree decides the run now.
            ok, said = _check_run(checks, source)(made.tree, made.sha)
            passed = ok
            if said:
                output = f"{output}\n{said}"
        return passed, made.readable(f"{made.header}\n{output}")


def try_to_break(spec_dir: Path, framework: str, seconds: float, *, repo: Optional[str] = None,
                 base_ref: Optional[str] = None, protected_paths=None, given: Collection[str] = (),
                 ) -> str:
    """What the attempt's tests notice when its code is broken on purpose, as
    lines for the run's output (test_strength.measure). "" for a framework
    whose tests do not run on this host."""
    framework = _FRAMEWORK_ALIASES.get(framework, framework)
    if framework not in LOCAL_FRAMEWORKS:
        return ""
    source = repository_source(repo) if repo else None
    if repo and source is None:
        return ""
    ref = pinned_base_ref(spec_dir, repo, base_ref or "HEAD", source="delivery") if repo else None
    return test_strength.measure(
        spec_dir, framework, source, ref or base_ref,
        lambda cmd, tree, limit, env: _run_confined(cmd, tree, limit, what="tests", extra_env=env or None),
        _provision_node_modules, seconds, protected_paths, given)


def _run_in(root: Path, framework: str, timeout: int,
            test_folders: Collection[Path] = (),
            types: Optional[Callable[[], tuple[bool, str]]] = None,
            ) -> tuple[bool, str]:
    """One suite in *root*: a checkout, or a spec's folder.

    jest/vitest get a network-gated dependency-install phase first
    (_provision_node_modules); the test run itself is always offline.
    """
    if framework == "ctest":
        return ctest_run.run(root, timeout, lambda cmd, folder, limit: _run_confined(
            cmd, folder, limit, what="tests"))
    if framework in NODE_MODULES_FRAMEWORKS:
        ok, install_output = _provision_node_modules(root)
        if not ok:
            return False, install_output
    # The compiler runs after the packages are installed and before the tests:
    # a test may write a file the compiler would read. node:test installs
    # nothing, so it never gets here with a *types*.
    types_ok, types_output = True, ""
    if types is not None and framework in NODE_MODULES_FRAMEWORKS:
        types_ok, types_output = types()
    if framework == "jest":
        # The local binary, not `npx jest`: npx would try to FETCH jest when
        # it isn't installed, and the test sandbox has no network, so that
        # fails with a confusing registry error instead of a plain
        # "jest is not installed" (DEV-104).
        #
        # Overriding --testPathIgnorePatterns REPLACES jest's defaults, so
        # /node_modules/ has to be restated alongside retry_history — without
        # it jest would collect the test files of every installed package.
        raw_cmd = [
            "node_modules/.bin/jest", "--no-coverage", "--ci",
            "--testPathIgnorePatterns", "/node_modules/", "/retry_history/",
        ]
    elif framework == "vitest":
        # `run` is mandatory — bare `vitest` starts a watch server and never
        # exits, which would burn the whole timeout and report a hang.
        # --exclude likewise replaces vitest's defaults, so node_modules is
        # restated for the same reason as jest above.
        raw_cmd = [
            "node_modules/.bin/vitest", "run",
            "--exclude", "**/node_modules/**", "--exclude", "**/retry_history/**",
        ]
    elif framework == "node_test":
        # Node's built-in test runner (node:test). Zero external deps and no
        # network: the sandbox provides `node` on PATH via the bound Node
        # toolchain (see _wrap_in_sandbox / SANDBOX_NODE_ROOT).
        #
        # We enumerate the test files EXPLICITLY rather than letting `node --test`
        # auto-discover from the cwd, so we can exclude `retry_history/` — the
        # snapshots of prior retries. This mirrors the pytest path's
        # `--ignore retry_history`. Without it, every retry's stale snapshot is
        # re-run and its historical failures poison the result, so a JS spec
        # could never pass once it had retried (killed spec_54b2c1b3 on
        # 2026-07-15: a fixed `node:assert` typo kept failing from retry_0's
        # snapshot). Fall back to auto-discovery only if we find no test files.
        # In a checkout: the spec's tests and those beside them.
        test_files = sorted(
            rel.as_posix()
            for folder in ([root / f for f in sorted(test_folders)] or [root])
            for path in (folder.iterdir() if test_folders else folder.rglob("*"))
            if NODE_TEST_FILE_RE.search(path.name) and path.is_file()
            and "retry_history" not in (rel := path.relative_to(root)).parts
        )
        # Pin the TAP reporter explicitly. On Node >= 22 the default `--test`
        # reporter is `spec` even when stdout is piped (not a TTY), printing
        # `ℹ tests/pass/fail` instead of TAP's `# tests/pass/fail`. The
        # orchestrator's anti-hallucination guard (_NODE_TEST_SUMMARY_RE) only
        # recognises the TAP summary, so an unpinned reporter makes a genuinely
        # green run get force-failed as "no node:test summary detected". TAP is
        # what the structural validator — and every node_test test here —
        # expects, so make the pipeline reporter-default-independent.
        # An empty *test_files auto-discovers from cwd, preserving the fallback.
        raw_cmd = ["node", "--test", "--test-reporter=tap", *test_files]
    else:
        # `--import-mode=importlib`: import each test module by its full path
        # instead of pytest's default 'prepend' mode, which keys modules by
        # basename and inserts the test's dir on sys.path. Under 'prepend',
        # two test files that share a basename in different dirs (e.g.
        # `tests/test_spec.py` + `ParamountDemo/tests/test_spec.py`, or flat
        # vs nested across retries) collide and abort collection with
        # `import file mismatch` BEFORE any test runs — every retry then
        # FAILs on a harness artefact, not the code (killed spec_031e0aaa on
        # 2026-06-02). importlib imports by path, so duplicate basenames
        # coexist; it supersedes the fragile reviewer-test path normalization
        # as the real guard against this class of failure.
        #
        # `--ignore retry_history` still keeps pytest out of the
        # `_snapshot_retry` dirs so a retry's tests aren't double-collected
        # against the live ones (the snapshots feed the synthesis pass, not
        # a re-run).
        raw_cmd = [
            sys.executable, "-m", "pytest", "-v", "--tb=short",
            "--import-mode=importlib",
            "--ignore", str(root / "retry_history"),
            str(root),
        ]

    # No share_net: the test run itself is always offline, for every
    # framework. Only _provision_node_modules above opens the network.
    passed, output = _run_confined(raw_cmd, root, timeout, what="tests")
    if types_output:
        output = f"{output}\n{types_output}" if output else types_output
    return passed and types_ok, output


def _collect_patch_files(spec_dir: Path) -> tuple[list[dict], Optional[str]]:
    """Enumerate spec_dir as UTF-8 patch files for the Mac runner.

    Returns (patch_files, error). On binary-content encounter, returns
    ([], error_message) so the caller can fail fast.
    """
    patch_files: list[dict] = []
    spec_root = spec_dir.resolve()
    for p in sorted(spec_root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(spec_root).as_posix()
        if any(skip in rel.split("/") for skip in _SPEC_SKIP_PATTERNS):
            continue
        try:
            content = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return [], f"non-UTF8 file in spec: {rel} (binary patches not supported)"
        patch_files.append({"path": rel, "content": content})
    return patch_files, None


def _drop_protected(patch_files: list[dict],
                    protected_paths) -> tuple[list[dict], list[str]]:
    """Remove paths the spec puts off-limits, restoring them to the base.

    The runner materialises a git worktree at ``base_ref`` and then writes the
    patch files over it, so a path simply *not sent* keeps whatever the base
    commit has. That makes restoration free — no diff, no checkout, no
    round-trip — and it is why this is the cheap slice of DEV-400 that lands
    without waiting on attempt-branch transport.

    Returns (kept, dropped_paths).
    """
    if not protected_paths:
        return patch_files, []
    protected = checkout.repository_paths(protected_paths)
    if not protected:
        return patch_files, []
    kept, dropped = [], []
    for item in patch_files:
        if item["path"] in protected:
            dropped.append(item["path"])
        else:
            kept.append(item)
    return kept, dropped


# ── Transport failure, told apart from a test failure (DEV-538) ─────────────
#
# A dispatch that never reached the runner says nothing about the code, but it
# used to come back in the same `(False, str)` shape a genuine test failure
# does, leaving every caller to re-derive "this told us nothing" from the
# absence of two other things. This marker is the signal; is_runner_unreachable
# is how callers branch on it.
RUNNER_UNREACHABLE = "mac-runner unreachable"

# DEV-536: the runner's per-file overwrite record carries
# `suspected_reconstruction` (new_lines < old_lines * RUNNER_OVERWRITE_SHRINK_RATIO)
# and the orchestrator never read it, so the detector helped only someone
# reading the Mac's log by hand. It heads the output now — first, not last,
# as the runner does with its own integration warnings — so the reviewer, the
# retry feedback and the human at the gate all see it, and the daemon records
# it on the TEST_RAN row. Since DEV-492's read path removed the CAUSE, this is
# a regression detector: it is what says the read path has silently stopped
# working (a Mac not redeployed, a fetch failing soft, a table naming nothing).
RECONSTRUCTION_MARKER = "[suspected reconstruction]"

# DEV-850: heads the output of a device-leg dispatch that never ran on the
# device (refused by the runner, device locked or unplugged, runner too old).
# Must match mac_runner.server.DEVICE_UNAVAILABLE; the two hosts share no code.
DEVICE_UNAVAILABLE_MARKER = "[device-unavailable] "


def is_device_unavailable(output: str) -> bool:
    """True when a device-leg *output* says the leg did not run at all."""
    return (output or "").startswith(DEVICE_UNAVAILABLE_MARKER)


# Connection-level failures fail fast (the Mac is asleep, the tunnel is gone),
# so retrying is nearly free and covers DEV-518's link re-enumeration, which
# clears in seconds. A read timeout is the opposite: it has already waited the
# full window — 330s in run 8 — so a second attempt costs another one. Retry it
# once, in case the runner was mid-wake, and no more.
_DISPATCH_CONNECT_BACKOFFS = (5, 15)
_DISPATCH_READ_TIMEOUT_RETRIES = 1


def is_runner_unreachable(output: str) -> bool:
    """True when *output* is a transport failure rather than a test result."""
    return RUNNER_UNREACHABLE in (output or "")


def _single_runner() -> Runner:
    """The one of the two old settings; in a pool none of its names says "mac"."""
    return Runner("mac", MAC_RUNNER_URL.rstrip("/"), MAC_RUNNER_API_KEY)


def runner_version(runner: Optional[Runner] = None) -> "dict | None":
    """What a Mac runner is serving, or None when it cannot say (DEV-805).

    `mac_runner/*` deploys on the Mac alone, so a merge here changes nothing
    there until somebody pulls. Twice that has been invisible: DEV-705's
    timeout raise was inert for a day while the record called it fixed, and
    DEV-752's runner-side half could not be confirmed from this host at all.

    None on any failure, including an older runner with no such route — this
    is telemetry about the dispatch and must never be able to stop one.
    """
    runner = runner or _single_runner()
    try:
        resp = _SESSION.get(
            f"{runner.url}/v1/version",
            headers={"X-Runner-Key": runner.api_key}, timeout=15,
        )
    except requests.RequestException:
        return None
    if resp.status_code != 200:
        return None
    try:
        return resp.json()
    except ValueError:
        return None


def runner_repos() -> "list[str] | None":
    """The repositories the Mac runners have registered, or None when none of
    them can say (DEV-1114).

    None on any failure, including an older runner with no such route —
    a runner that does not answer is handled elsewhere and is no fault
    of the plan. Without a key it would only be refused, so it is not asked.
    """
    known = [_repos_of(runner) for runner in mac_pool.pool(_single_runner())]
    answered = [repos for repos in known if repos is not None]
    return list(dict.fromkeys(repo for repos in answered for repo in repos)) if answered else None


def _repos_of(runner: Runner) -> "list[str] | None":
    if not runner.api_key:
        return None
    try:
        resp = _SESSION.get(
            f"{runner.url}/v1/repos",
            headers={"X-Runner-Key": runner.api_key}, timeout=15,
        )
    except requests.RequestException:
        return None
    if resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    repos = data.get("repos")
    if not isinstance(repos, list):
        return None
    return repos


def _log_runner_version(framework: str, timeout: int, runner: Optional[Runner] = None) -> None:
    """One line per dispatch naming the runner's commit, and a warning when its
    timeout table disagrees with ours.

    The effective budget is the MINIMUM of the two tables, so a raise on one
    host alone is inert. Saying which value will actually apply costs one line
    and is the whole of what DEV-705 lost a day to.
    """
    info = runner_version(runner) if runner else runner_version()
    if info is None:
        logger.info("mac-runner version: unknown (no /v1/version route — the "
                    "runner predates DEV-805, so mac_runner fixes merged since "
                    "cannot be confirmed live from here)")
        return
    commit = (info.get("commit") or "unknown")[:12]
    dirty = " DIRTY" if info.get("dirty") else ""
    logger.info("mac-runner version: %s%s", commit, dirty)
    theirs = (info.get("timeouts") or {}).get(framework)
    ours = DEFAULT_TIMEOUTS.get(framework)
    if theirs is not None and ours is not None and theirs != ours:
        logger.warning(
            "mac-runner's %s default is %ds and ours is %ds — the effective "
            "budget is the minimum, so whichever table was raised alone is "
            "inert (DEV-705/DEV-805). This dispatch asks for %ds.",
            framework, theirs, ours, timeout)


def _dispatch_with_retry(url: str, payload: dict, headers: dict,
                         http_timeout: int, *, another: bool = False):
    """POST to the runner, retrying transport failures with bounded backoff.

    With *another* runner to turn to, one that was never reached is not waited
    for. Raises the last requests.RequestException if every attempt fails.
    """
    read_timeouts = 0
    connect_attempt = 0
    while True:
        try:
            return _SESSION.post(url, json=payload, headers=headers,
                                 timeout=http_timeout)
        except requests.Timeout as e:
            if another and mac_pool.never_arrived(e):
                raise
            read_timeouts += 1
            if read_timeouts > _DISPATCH_READ_TIMEOUT_RETRIES:
                raise
            logger.warning("mac-runner read timeout after %ds — retrying once "
                           "in case the runner was waking (%s)",
                           http_timeout, e)
        except requests.ConnectionError as e:
            if (connect_attempt >= len(_DISPATCH_CONNECT_BACKOFFS)
                    or (another and mac_pool.never_arrived(e))):
                raise
            delay = _DISPATCH_CONNECT_BACKOFFS[connect_attempt]
            connect_attempt += 1
            logger.warning("mac-runner unreachable (%s) — retry %d/%d in %ds",
                           type(e).__name__, connect_attempt,
                           len(_DISPATCH_CONNECT_BACKOFFS), delay)
            time.sleep(delay)


def _send_to_a_runner(runners: list[Runner], payload: dict, http_timeout: int,
                      ) -> "tuple[requests.Response | None, str, str]":
    """Send a test run to the Mac that fits it best.

    Returns (response, the runner's name, ""), or (None, "", the reason). The
    name is empty for a pool of one, whose output stays what it always was.
    A runner that was never reached is passed over for the next. One that took
    the run and was lost may still be at work on it, so nobody else gets it.
    """
    framework, timeout, spec = payload["framework"], payload["timeout"], payload["spec_id"]
    if len(runners) == 1:
        _log_runner_version(framework, timeout)
        resp, why_not = _post_run(runners[0], payload, http_timeout)
        return resp, "", why_not

    states = mac_pool.ask(runners, runner_version)
    left, unreached = list(runners), ""
    while True:
        with mac_pool.reserved(left, states, repo=payload["repo"], framework=framework,
                               on_device=bool(payload.get("on_device")), spec=spec) as choice:
            runner = choice.runner
            if runner is None:
                return None, "", unreached or _no_runner(choice, payload)
            left.remove(runner)
            logger.info("spec %s: %s goes to the Mac runner %s (%s)",
                        spec, framework, runner.name, choice.reason)
            _log_runner_version(framework, timeout, runner)
            try:
                resp, why_not = _post_run(runner, payload, http_timeout, another=bool(left))
            except requests.RequestException as e:
                unreached = f"{RUNNER_UNREACHABLE} at {runner.url}: {e}"
                logger.warning("the Mac runner %s was not reached, trying the next: %s", runner.name, e)
                continue
            if resp is not None:
                mac_pool.remember(spec, runner)
            return resp, runner.name, why_not


def _no_runner(choice: Choice, payload: dict) -> str:
    """Why a run went to nobody, in the words its callers already know."""
    if any(why == NO_ANSWER for _, why in choice.skipped):
        # The one that is silent may be the one that fits.
        return f"{RUNNER_UNREACHABLE}: {mac_pool.said(choice)}"
    if payload.get("on_device"):
        return f"{DEVICE_UNAVAILABLE_MARKER}{mac_pool.said(choice)}"
    # As a single runner says it, and read like that: a fault of the settings.
    return f"mac-runner HTTP 400: {mac_pool.said(choice)}"


def _post_run(runner: Runner, payload: dict, http_timeout: int, *, another: bool = False,
              ) -> "tuple[requests.Response | None, str]":
    """(response, "") or (None, why there is none). With *another* runner to
    turn to, one that was never reached raises."""
    url = f"{runner.url}/v1/run_tests"
    logger.info("dispatching %s to mac-runner %s (timeout=%ds, %d files)",
                payload["framework"], url, payload["timeout"], len(payload["patch_files"]))
    send = partial(_dispatch_with_retry, another=True) if another else _dispatch_with_retry
    try:
        return send(url, payload, {"X-Runner-Key": runner.api_key}, http_timeout), ""
    except requests.RequestException as e:
        if another and mac_pool.never_arrived(e):
            raise
        return None, f"{RUNNER_UNREACHABLE} at {url}: {e}"


def _run_mac_runner_tests(
    spec_dir: Path,
    framework: str,
    timeout: int,
    *,
    repo: Optional[str],
    base_ref: str = "HEAD",
    scheme: Optional[str] = None,
    destination: Optional[str] = None,
    configuration: Optional[str] = None,
    workspace: Optional[str] = None,
    project: Optional[str] = None,
    filter: Optional[str] = None,
    skip_filter: Optional[str] = None,
    protected_paths: Optional[list] = None,
    on_device: bool = False,
    unapproved_paths: Optional[list] = None,
) -> tuple[bool, str]:
    """Dispatch swift_test / xcodebuild_test to the Mac runner over HTTP.

    *unapproved_paths* are workspace files written after the code-review
    gate; they are not sent, so the worktree keeps base_ref's version (or
    nothing) at each.
    """
    runners = mac_pool.pool(_single_runner())
    if not any(runner.api_key for runner in runners):
        return False, (
            "MAC_RUNNER_API_KEY is not set on the orchestrator. Configure "
            "MAC_RUNNER_URL and MAC_RUNNER_API_KEY in ~/.config/coding-model-server/.env "
            "to dispatch Swift/Xcode tests to the Mac runner."
        )
    if not repo:
        return False, (
            f"{framework} requires a 'repo' (symbolic name registered in the "
            f"Mac runner's repos.yml). Add it to the spec's test_strategy block."
        )

    patch_files, err = _collect_patch_files(spec_dir)
    if err:
        return False, err
    if unapproved_paths:
        unapproved = set(unapproved_paths)
        patch_files = [f for f in patch_files if f["path"] not in unapproved]

    # DEV-427: files the spec declares off-limits are never sent, so the
    # worktree keeps the base_ref version of each.
    patch_files, dropped_protected = _drop_protected(patch_files, protected_paths)
    if dropped_protected:
        logger.warning("restoring %d protected path(s) to %s: %s",
                       len(dropped_protected), base_ref,
                       ", ".join(dropped_protected))

    pinned = pinned_base_ref(spec_dir, repo, base_ref)
    if pinned:
        logger.info("spec %s: dispatching %s@%s pinned to %s, the commit its "
                    "context was read at", spec_dir.name, repo, base_ref, pinned[:12])
    payload: dict = {
        "spec_id": spec_dir.name,
        "repo": repo,
        "base_ref": pinned or base_ref,
        "patch_files": patch_files,
        "framework": framework,
        "timeout": timeout,
    }
    for key, val in (("scheme", scheme), ("destination", destination),
                     ("configuration", configuration), ("workspace", workspace),
                     ("project", project), ("filter", filter),
                     ("skip_filter", skip_filter)):
        if val is not None:
            payload[key] = val
    if on_device:
        # Absent unless set, so every other payload is what it always was.
        payload["on_device"] = True

    # The runner spends up to its resolve budget BEFORE the test's own
    # timeout starts, then packages the response. With only 30s of headroom a
    # slow resolve followed by a long test outlived the HTTP call, which read
    # as RUNNER_UNREACHABLE and dispatched the whole run a second time
    # (DEV-920).
    http_timeout = timeout + MAC_RUNNER_HTTP_HEADROOM

    resp, runner, why_not = _send_to_a_runner(runners, payload, http_timeout)
    if resp is None:
        return False, why_not

    if resp.status_code != 200:
        return False, f"mac-runner HTTP {resp.status_code}: {resp.text[:2000]}"

    try:
        data = resp.json()
    except ValueError:
        return False, f"mac-runner returned non-JSON response: {resp.text[:2000]}"

    # The same cap local output gets: what the runner sends back goes on into
    # gates, events and prompts (DEV-920).
    output = _truncate(str(data.get("output", "")))
    if on_device and data.get("on_device") is not True:
        # The runner ignores fields it does not know, so one that predates
        # DEV-850 has just run this as an ordinary (VM or simulator) test. That
        # is no device verdict either way.
        return False, (
            f"{DEVICE_UNAVAILABLE_MARKER}the Mac runner did not honour "
            "on_device — it predates DEV-850; pull mac_runner on the Mac and "
            "restart the runner")
    if on_device and output.startswith(DEVICE_UNAVAILABLE_MARKER):
        # Returned before the notes below are prepended: callers read the
        # marker at the head of the output, and nothing ran for them to annotate.
        return False, output
    # DEV-1084: the commit built, as a header the TEST_RAN writers parse. Under
    # the warning blocks below, which must stay first. A runner that predates
    # it sends no ref_state, and its output is left as it was.
    state = data.get("ref_state")
    if isinstance(state, dict):
        built = RunnerRef(ref=base_ref, sha=str(state.get("local_sha") or "unknown"),
                          in_sync=state.get("in_sync"), pinned=bool(pinned), runner=runner)
        if state.get("note"):
            logger.info("spec %s: runner: %s", spec_dir.name, state["note"])
        output = built.header() + "\n" + output
    reconstructed = [ow for ow in (data.get("overwrites") or [])
                     if isinstance(ow, dict) and ow.get("suspected_reconstruction")]
    if reconstructed:
        output = (
            f"{RECONSTRUCTION_MARKER} {len(reconstructed)} existing file(s) "
            "were REPLACED by a much smaller version. A file the implementer "
            "never read, re-emitted from imagination (DEV-492): an edit does "
            "not shrink a file like this. Treat the shrunken file as suspect "
            "before anything else in this output:\n"
            + "".join(f"  - {ow.get('path')}: {ow.get('old_lines')} -> "
                      f"{ow.get('new_lines')} lines\n" for ow in reconstructed)
            + "\n" + output
        )
    if dropped_protected:
        # Say so in the output the reviewer and the retry both read: silently
        # discarding the implementer's version of a file would be its own
        # surprise.
        output = (
            "[protected paths] the implementer modified "
            f"{len(dropped_protected)} off-limits file(s); each was restored "
            f"to {base_ref} and its version was NOT used:\n"
            + "".join(f"  - {p}\n" for p in dropped_protected)
            + "\n" + output
        )
    return bool(data.get("passed")), output


def _is_self_target_repo(repo: str) -> bool:
    """True when *repo* names this very repository and it is a git checkout."""
    return bool(repo) and repo == SELF_REPO_NAME and \
        (_SERVER_REPO_ROOT / ".git").exists()


def _reject_unsafe_read_path(rel: str) -> Optional[str]:
    """Mirror of the runner's check: `git show ref:path` cannot leave the
    tree anyway, but a clear refusal beats a confusing git error."""
    if not rel or not rel.strip():
        return "empty path"
    if rel.startswith("/"):
        return "absolute paths are not accepted"
    if ".." in Path(rel).parts:
        return "path escapes the repository"
    return None


def unsafe_ref_reason(ref: object) -> Optional[str]:
    """Reason to refuse *ref* as a git revision, or None if it is usable.

    base_ref comes from the plan, which a model writes. Interpolated into
    `git show <ref>:<path>` a value starting with "-" is parsed as an option
    (`--output=<file>` writes a file), and `--` cannot help because the ref
    and the path are one argument. Whitespace and control characters are
    never part of a ref name, so they only ever mean a malformed or hostile
    value.
    """
    if not isinstance(ref, str) or not ref:
        return "base_ref is empty"
    if ref.startswith("-"):
        return f"base_ref {ref!r} starts with '-' and would be read as a git option"
    if any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7f for c in ref):
        return f"base_ref {ref!r} contains whitespace or a control character"
    return None


_LOCAL_READ_PER_FILE_MAX_BYTES = 2_000_000


def _read_local_repo_files(root: Path, paths: list[str], base_ref: str,
                           ) -> tuple[list[tuple[str, str]], list[str]]:
    """`git show <base_ref>:<path>` in *root* for every path — files as their
    text, directories as git's own `tree <ref>:<dir>/` listing — with the same
    in-band per-path problems the runner returns (DEV-674)."""
    files: list[tuple[str, str]] = []
    problems: list[str] = []
    ref_err = unsafe_ref_reason(base_ref)
    if ref_err:
        return [], [f"{rel}: {ref_err}" for rel in paths]
    for rel in paths:
        err = _reject_unsafe_read_path(rel)
        if err:
            problems.append(f"{rel}: {err}")
            continue
        try:
            proc = subprocess.run(["git", "-C", str(root), "show", "--end-of-options",
                                   f"{base_ref}:{rel}"],
                                  capture_output=True, check=False)
        except OSError as e:
            problems.append(f"{rel}: git unavailable: {e}")
            continue
        if proc.returncode != 0:
            detail = proc.stderr.decode("utf-8", "replace").strip()
            problems.append(f"{rel}: {(detail or 'git show failed')[:300]}")
            continue
        if len(proc.stdout) > _LOCAL_READ_PER_FILE_MAX_BYTES:
            problems.append(f"{rel}: file too large ({len(proc.stdout)} bytes)")
            continue
        files.append((rel, proc.stdout.decode("utf-8", "replace")))
    return files, problems


def _read_from_a_runner(payload: dict, timeout: int) -> requests.Response:
    """Ask for files at the first Mac that has the repository and answers.

    Raises the last transport failure. When no runner knows the repository,
    the first one is asked and says so itself.
    """
    runners = mac_pool.pool(_single_runner())
    if len(runners) > 1:
        states = mac_pool.ask(runners, runner_version)
        knows = [r for r in runners if (caps := states[r.name]) and (
            caps.repos is None or payload["repo"] in caps.repos)]
        runners = knows or runners[:1]
    for n, runner in enumerate(runners, start=1):
        try:
            return _SESSION.post(f"{runner.url}/v1/read_files", json=payload,
                                 headers={"X-Runner-Key": runner.api_key}, timeout=timeout)
        except requests.RequestException as e:
            if n == len(runners):
                raise
            logger.warning("read_files: the Mac runner %s did not answer, trying the next: %s", runner.name, e)
    raise AssertionError("a pool has at least one runner")


def fetch_repo_files(
    repo: str,
    paths: list[str],
    base_ref: str = "HEAD",
    timeout: int = 30,
    ref_state: Optional[dict] = None,
    framework: Optional[str] = None,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Read *paths* from the Mac runner at *base_ref* (DEV-492).

    *framework*, when it is one whose tests run on this host in a tree built
    from the repository's local delivery remote, moves the read there too
    (see :func:`tested_repository`); the runner is then not asked at all.

    Returns ``(files, problems)`` — files as (path, content) pairs, problems as
    human-readable strings naming what could not be read.

    **Fails soft by design.** If the runner is unreachable, or is an older
    build with no ``/v1/read_files`` route, this returns no files and one
    problem rather than raising. The implementer then runs exactly as it did
    before this feature existed: worse, but not broken. That property is what
    lets the two hosts be deployed in either order, and keeps a Mac restart
    mid-flight from failing a spec.

    The timeout is short on purpose. This is a git read, not a build — if it
    has not answered in 30s the link is in trouble, and stalling the whole
    execution pass behind it buys nothing.

    *ref_state*, when given, is FILLED IN with which commit the read was
    actually served from and whether the serving clone is current (DEV-701).
    A caller-owned dict rather than a third return value, because this is
    telemetry riding along with the answer and every existing caller unpacks
    a 2-tuple. Deliberately NOT folded into *problems*: a stale clone is not
    a per-path failure, and adding an unprefixed entry there would make
    :func:`problems_indicate_runner_outage` read a healthy runner as an
    outage.

    An older runner returns no ``ref_state`` at all, in which case the dict
    is left with ``in_sync`` absent — unknown, which is not the same as clear.
    """
    if not paths:
        return [], []
    ref_err = unsafe_ref_reason(base_ref)
    if ref_err:
        # Per-path, so the caller reads it as an answer about these files
        # and not as a runner outage to wait out.
        logger.warning("read_files: repo=%s refused — %s", repo, ref_err)
        return [], [f"{rel}: {ref_err}" for rel in paths]
    # Where its tests run, and for this repository always here: a read from the
    # Mac's clone of it once gave back a file from before a merged fix (DEV-674).
    tested = repository_source(repo, fetch=True) if (
        tests_on_this_host(framework) or _is_self_target_repo(repo)) else None
    if tested is not None and not Path(tested).is_dir():
        # One problem that names no path: the spec waits, as for a Mac that is off.
        # A missing copy must not read as "these files do not exist yet".
        return [], [f"could not reach the remote of {repo}, and there is no copy of it on this host"]
    if tested is not None:
        local_files, local_problems = _read_local_repo_files(Path(tested), paths, base_ref)
        sha = _git_in(Path(tested), "rev-parse", "--verify", "--quiet",
                      f"{base_ref}^{{commit}}").stdout.strip()
        if ref_state is not None:
            ref_state.update({"ref": base_ref, "local_sha": sha or "?",
                              "remote": tested, "remote_sha": sha or "?",
                              "source": "delivery", "in_sync": True,
                              **({"note": stale} if (stale := repository_copy.note(tested)) else {})})
        logger.info("read_files: repo=%s source=delivery sha=%s ref=%s requested=%d got=%d problems=%d",
                    repo, sha[:12] or "?", base_ref, len(paths),
                    len(local_files), len(local_problems))
        return local_files, local_problems
    payload = {"repo": repo, "base_ref": base_ref, "paths": list(paths)}
    try:
        resp = _read_from_a_runner(payload, timeout)
    except requests.RequestException as e:
        problem = f"could not reach the runner's read path: {e}"
        logger.warning("read_files: repo=%s ref=%s requested=%d FAILED — %s",
                       repo, base_ref, len(paths), problem)
        return [], [problem]
    # Every early return below is a whole-fetch failure, and each one used to
    # be silent: the caller folds it into `problems` and the pass continues
    # with less context than it asked for. 747 auth rejections accumulated
    # this way with no line in either host's log. Log before returning, so the
    # count is recoverable from the journal rather than only from the runner's
    # access log.
    if resp.status_code == 404:
        problem = "runner has no /v1/read_files route (needs redeploy)"
        logger.warning("read_files: repo=%s ref=%s requested=%d FAILED — %s",
                       repo, base_ref, len(paths), problem)
        return [], [problem]
    if resp.status_code != 200:
        problem = f"read_files HTTP {resp.status_code}: {resp.text[:300]}"
        hint = ""
        if resp.status_code == 401:
            hint = (" — the runner rejected this host's key; check that "
                    "MAC_RUNNER_API_KEY here matches CODING_MODEL_RUNNER_API_KEY "
                    "on the Mac, and that no second mac_runner.server is "
                    "answering this port locally")
        logger.warning("read_files: repo=%s ref=%s requested=%d FAILED — %s%s",
                       repo, base_ref, len(paths), problem, hint)
        return [], [problem]
    try:
        data = resp.json()
    except ValueError:
        return [], ["read_files returned a non-JSON response"]

    files: list[tuple[str, str]] = []
    problems: list[str] = []
    for item in data.get("files") or []:
        path = str(item.get("path", ""))
        content = item.get("content")
        if content is None:
            problems.append(f"{path}: {item.get('error') or 'unreadable'}")
        else:
            files.append((path, content))
    state = data.get("ref_state")
    if isinstance(state, dict):
        state = _judged_against_local_delivery(repo, base_ref, state)
        if ref_state is not None:
            ref_state.update(state)
            ref_state.setdefault("source", "runner")
        if state.get("in_sync") is False:
            # DEV-701: run 39 built a whole Centipede slice on a clone that
            # predated the previous one. Every stage passed; the branch only
            # read as destructive when compared against origin, after the
            # compute was spent. This is the warning that was missing.
            logger.warning(
                "read_files: STALE CLONE serving repo=%s — %s",
                repo, state.get("note") or "local ref is not the remote ref")
        elif state.get("in_sync") is None:
            logger.info("read_files: repo=%s staleness UNKNOWN (%s)",
                        repo, state.get("note") or "no remote comparison")
    logger.info("read_files: repo=%s ref=%s sha=%s requested=%d got=%d problems=%d",
                repo, base_ref,
                str((state or {}).get("local_sha") or "?")[:12] if isinstance(state, dict) else "?",
                len(paths), len(files), len(problems))
    return files, problems


def _local_delivery_repository(repo: str) -> "Path | None":
    """The repository's delivery remote when that is a directory on this host,
    else None (a GitHub URL, an unset remote, a path that is not there)."""
    from . import delivery          # delivery does not import this module
    url = delivery.delivery_remotes().get(repo) or ""
    if url.startswith("file://"):
        url = url[len("file://"):]
    if not url.startswith("/"):
        return None
    path = Path(url)
    return path if path.is_dir() else None


def _git_in(repository: Path, *args: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(["git", "--git-dir", str(repository), *args],
                          capture_output=True, text=True, timeout=10, check=False)


def _judged_against_local_delivery(repo: str, base_ref: str, state: dict) -> dict:
    """*state* as the runner reported it, or re-judged against the repository's
    local delivery remote when it has one (DEV-1024).

    The runner compares its clone with the clone's `origin`. For a repository
    that delivers to a bare repository on this host, `origin` is somewhere
    else: the client's GitHub, which is held back on purpose until the
    operator pushes. There the runner's "NOT origin/<ref>" is true of every
    read and says the opposite of what matters, since the clone is ahead. The
    reference that answers "is this clone current?" is the delivery
    repository, so the clone is judged against that:

    * the same commit: in sync;
    * the clone is an ancestor of the delivery branch: behind, which is the
      DEV-701 case and still a warning;
    * the clone is ahead of the delivery branch, or at a commit the delivery
      repository has never received: current, with a note saying which;
    * both hold commits the other lacks: not in sync.

    Anything that cannot be read leaves the runner's answer alone. Never
    raises: this is telemetry riding on a read.
    """
    local = state.get("local_sha")
    if not local:
        return state
    try:
        repository = _local_delivery_repository(repo)
        if repository is None:
            return state
        found = _git_in(repository, "rev-parse", "--verify", "--quiet",
                        f"refs/heads/{base_ref}^{{commit}}")
        reference = found.stdout.strip()
        if found.returncode != 0 or not reference:
            return state
        judged = {**state, "remote": str(repository), "remote_sha": reference}
        if reference == local:
            return {**judged, "in_sync": True, "note": None}

        def is_ancestor(older: str, newer: str) -> bool:
            return _git_in(repository, "merge-base", "--is-ancestor",
                           older, newer).returncode == 0

        known = _git_in(repository, "cat-file", "-e", f"{local}^{{commit}}").returncode == 0
        if known and is_ancestor(local, reference):
            return {**judged, "in_sync": False, "note": (
                f"this clone's {base_ref} is BEHIND the delivery repository "
                f"{repository}: it is serving {local[:12]} while the delivery "
                f"branch is at {reference[:12]}; every file read here predates "
                f"whatever was delivered since")}
        if not known:
            # A commit the delivery repository has never received cannot be
            # one it has moved past.
            return {**judged, "in_sync": True, "note": (
                f"this clone's {base_ref} ({local[:12]}) is a commit the "
                f"delivery repository {repository} does not hold; it is not "
                f"behind its branch ({reference[:12]})")}
        if is_ancestor(reference, local):
            return {**judged, "in_sync": True, "note": (
                f"this clone's {base_ref} ({local[:12]}) is ahead of the "
                f"delivery repository {repository} ({reference[:12]})")}
        return {**judged, "in_sync": False, "note": (
            f"this clone's {base_ref} ({local[:12]}) and the delivery "
            f"repository {repository} ({reference[:12]}) have each moved "
            f"without the other")}
    except Exception as exc:
        logger.info("read_files: repo=%s could not be compared with its "
                    "delivery repository (%s); keeping the runner's answer", repo, exc)
        return state


def problems_indicate_runner_outage(
    problems: list[str], requested_paths: list[str],
) -> bool:
    """True when a fetch_repo_files problem list means the WHOLE fetch failed
    (DEV-620): the transport-class early returns above each produce exactly one
    problem that is not prefixed by any requested path. Per-path problems
    ("<path>: not found") mean the runner answered — those files are simply
    being created, which is not an outage."""
    if len(problems) != 1:
        return False
    return not any(problems[0].startswith(f"{p}:") for p in requested_paths)


def run_tests(
    spec_dir: Path,
    framework: str = "pytest",
    timeout: Optional[int] = None,
    **framework_opts,
) -> tuple[bool, str]:
    """Run tests for a spec.

    Dispatches by framework:
      - pytest / python / node_test / ctest → local (bwrap sandbox on Linux)
      - jest / vitest            → local, preceded by a network-gated
                                   dependency-install phase (DEV-104)
      - swift_test               → Mac runner HTTP dispatch; requires `repo`
      - xcodebuild_test          → Mac runner HTTP dispatch; requires `repo` + `scheme`

    framework_opts carries the framework-specific configuration from the
    planner's test_strategy block (repo, base_ref, scheme, destination,
    configuration, workspace, project, filter, protected_paths) — unknown
    keys are ignored.

    protected_paths (Apple frameworks only) names repo-relative files the
    spec puts off-limits. They are dropped from the dispatch payload, so the
    worktree keeps the base_ref version of each (DEV-427).

    on_device (xcodebuild_test only, DEV-850) asks the runner to test on the
    attached physical device. An output headed by DEVICE_UNAVAILABLE_MARKER
    means that leg did not run.

    Returns (passed, combined_output).
    """
    framework = _FRAMEWORK_ALIASES.get(framework, framework)

    # An unrecognised framework used to fall through to the local branch, whose
    # own else-arm is pytest. A plan asking for Apple tests therefore ran pytest
    # against whatever happened to be in the spec dir and reported the result as
    # authoritative — a placeholder `def test_stub(): pass` scored a PASS and a
    # spec with only XCTest files scored "no tests ran" (DEV-392). Refuse instead.
    if framework not in KNOWN_FRAMEWORKS:
        return False, (
            f"unknown test framework {framework!r}. Known frameworks: "
            f"{', '.join(sorted(KNOWN_FRAMEWORKS))}. Apple targets must use "
            f"'xcodebuild_test' (app/scheme) or 'swift_test' (SwiftPM); refusing "
            f"to fall back to a local runner, which would test the wrong thing."
        )

    if framework_opts.get("on_device") and framework != "xcodebuild_test":
        # Any other framework would silently run its ordinary suite again and
        # report it as the device leg.
        return False, (f"{DEVICE_UNAVAILABLE_MARKER}on_device needs framework "
                       f"xcodebuild_test, not {framework}")

    effective_timeout = timeout if timeout is not None else DEFAULT_TIMEOUTS.get(framework, 120)

    if framework in ("swift_test", "xcodebuild_test"):
        passed, output = _run_mac_runner_tests(
            spec_dir, framework, effective_timeout,
            repo=framework_opts.get("repo"),
            base_ref=framework_opts.get("base_ref", "HEAD"),
            scheme=framework_opts.get("scheme"),
            destination=framework_opts.get("destination"),
            configuration=framework_opts.get("configuration"),
            workspace=framework_opts.get("workspace"),
            project=framework_opts.get("project"),
            filter=framework_opts.get("filter"),
            # DEV-713: the operator's quarantine for a known flake (DEV-603).
            skip_filter=framework_opts.get("skip_filter"),
            protected_paths=framework_opts.get("protected_paths"),
            on_device=bool(framework_opts.get("on_device")),
            unapproved_paths=framework_opts.get("unapproved_paths"),
        )
    else:
        passed, output = _run_local_tests(spec_dir, framework, effective_timeout,
                                          repo=framework_opts.get("repo"),
                                          base_ref=framework_opts.get("base_ref"),
                                          protected_paths=framework_opts.get("protected_paths"),
                                          checks=framework_opts.get("checks"))

    logger.info("test result: %s (%d chars output)",
                "PASS" if passed else "FAIL", len(output))
    return passed, (output or "").strip()


# ── DEV-700: count test declarations per framework ───────────────────────────


def count_test_declarations(source: str, framework: str, path: str = "") -> int:
    """Count test declarations in *source* for the given *framework*.

    Returns an integer count of test function declarations found. This is a
    pure helper that does not perform any I/O and has no side effects.

    The count is the framework's language pack's (``count_tests``): pytest
    counts `def test_...(`; swift_test and xcodebuild_test count XCTest
    `func test…(` and swift-testing `@Test`. A framework whose pack does not
    count (jest, vitest, node_test), an unknown framework, or an
    empty/whitespace-only source returns 0. With a *path*, an Objective-C file
    in an Xcode project is counted by its own rules (DEV-1226).
    """
    source = source.strip()
    if not source:
        return 0

    # Normalize framework name using existing aliases
    normalized_framework = _FRAMEWORK_ALIASES.get(framework.lower(), framework.lower())

    return languages.count_tests_in(path, source, normalized_framework)


def declaration_delta(
    before: dict[str, str],
    after: dict[str, str],
    framework: str,
) -> dict[str, int]:
    """Compute per-file delta of test declarations between two snapshots.

    Takes two dictionaries mapping file paths to source text (before/after),
    counts test declarations using *framework*'s rules, and returns a dictionary
    mapping only those paths where the count changed. A path present in `after`
    but not `before` contributes its full count; unchanged paths are absent.

    This function is pure — it does not mutate inputs and performs no I/O.
    """
    result: dict[str, int] = {}
    
    all_paths = set(before.keys()) | set(after.keys())
    
    for path in all_paths:
        before_count = count_test_declarations(before.get(path, ""), framework, path)
        after_count = count_test_declarations(after.get(path, ""), framework, path)
        
        delta = after_count - before_count
        if delta != 0:
            result[path] = delta
    
    return result
