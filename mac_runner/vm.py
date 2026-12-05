"""Ephemeral tart VM execution for frameworks sandbox-exec cannot contain.

DEV-422 (design: DEV-417, evidence: DEV-403): app-hosted XCTest hangs for the
full test-launch timeout under sandbox-exec regardless of profile, so those
runs dispatch into a throwaway macOS VM instead of running unsandboxed on the
host. The guest boots its own logged-in Aqua session, which is also what lets
XCUITest run at all (DEV-295 — on the host it dies with SIGKILL before
establishing connection).

Containment properties (spike DEV-421, Mac Studio 2026-08-03): separate
kernel, separate TCC domain, no host keychain/files reachable, and the guest
signs ad-hoc (CODE_SIGN_IDENTITY=-) — no signing identity, keychain, or
password ever enters the VM. Measured overhead: clone ~0 s (APFS
copy-on-write), boot-to-ssh ~19 s, 1.2 GB worktree rsync ~10 s; a warm test
run in the guest beat the host baseline.

The base image must be pulled once by the operator (`tart pull <image>`,
tens of GB) — this module never pulls, so a run can't stall on an 80 GB
download. Guest ssh uses the image's stock credentials via sshpass; the
guest is NAT-local and destroyed after every run, so the credentials guard
nothing durable.
"""
from __future__ import annotations

import logging
import shlex
import shutil
import subprocess
import threading
import tempfile
import time
import uuid
from pathlib import Path

from .config import Config

logger = logging.getLogger("mac_runner.vm")

# Fixed guest-side layout. The cirruslabs images auto-log-in "admin".
GUEST_HOME = "/Users/admin"
GUEST_WORKTREE = f"{GUEST_HOME}/work"
GUEST_DERIVED_DATA = f"{GUEST_HOME}/dd"
# Where a warm SwiftPM clone cache lands in the guest (DEV-721). Deliberately
# NOT under GUEST_DERIVED_DATA: xcodebuild is pointed at it with
# -clonedSourcePackagesDirPath, and keeping it separate means a future change
# to DerivedData handling cannot silently drop the cache.
GUEST_PKG_CACHE = f"{GUEST_HOME}/pkgcache"

_SSH_OPTS = [
    # Every guest is minted fresh, so its host key is always unknown; pinning
    # would just wedge the run. LogLevel=ERROR drops the per-connection
    # known-hosts warning that would otherwise land in every test output.
    "-o", "StrictHostKeyChecking=no",
    "-o", "UserKnownHostsFile=/dev/null",
    "-o", "LogLevel=ERROR",
    "-o", "ConnectTimeout=5",
    # Password auth ONLY, and none of the host's ssh identity: with an agent
    # loaded, ssh offers every key first and the guest cuts the connection at
    # MaxAuthTries — "Too many authentication failures" — before the password
    # is ever tried. Killed a real deploy run the moment the runner had an
    # agent in reach. -F /dev/null also keeps ~/.ssh/config's per-host rules
    # out of a connection to a throwaway NAT-local guest.
    "-F", "/dev/null",
    "-o", "IdentitiesOnly=yes",
    "-o", "IdentityAgent=none",
    "-o", "PubkeyAuthentication=no",
    "-o", "PreferredAuthentications=password",
    "-o", "NumberOfPasswordPrompts=1",
]

# Bounds for the non-test stages. The test step itself runs under the
# request's own timeout budget.
CLONE_TIMEOUT = 300
SYNC_TIMEOUT = 600
TEARDOWN_TIMEOUT = 60
# How long a dispatch waits for the single VM slot before refusing.
VM_SLOT_TIMEOUT = 30


class VMError(RuntimeError):
    pass


# DEV-817: twice a guest refused an ssh login moments after _wait_for_ssh's
# probe had logged in ("Permission denied (publickey,password,
# keyboard-interactive)" on the worktree sync, runs 59 and 60), while every
# other dispatch on the same host and image passed. The likeliest cause is the
# guest's auth still settling after first boot, but the runner log never said
# how far apart the probe and the refusal were. So: retry an auth refusal only,
# after short waits, and put each refusal's offset from the probe in the
# artifact. Any other rsync failure fails at once, as before.
AUTH_RETRY_DELAYS = (2, 4, 8)
_AUTH_REFUSAL = "permission denied"


def _rsync_to_guest(args: "list[str]", ready_at: float,
                    what: str) -> "tuple[subprocess.CompletedProcess, str]":
    """Run one rsync to the guest; returns (result, note for the artifact)."""
    result = subprocess.run(args, capture_output=True, text=True,
                            timeout=SYNC_TIMEOUT)
    refused_at: "list[float]" = []
    for delay in AUTH_RETRY_DELAYS:
        if (result.returncode == 0
                or _AUTH_REFUSAL not in (result.stderr or "").lower()):
            break
        refused_at.append(time.monotonic() - ready_at)
        logger.warning("%s: guest refused ssh auth %.1fs after the boot probe "
                       "logged in — retrying in %ds (DEV-817)", what,
                       refused_at[-1], delay)
        time.sleep(delay)
        result = subprocess.run(args, capture_output=True, text=True,
                                timeout=SYNC_TIMEOUT)
    if not refused_at:
        return result, ""
    offsets = ", ".join(f"+{s:.1f}s" for s in refused_at)
    outcome = ("then accepted it" if result.returncode == 0
               else "and was still refusing when the retries ran out")
    return result, (f"[vm] {what}: the guest refused ssh auth "
                    f"{len(refused_at)} time(s) after the boot probe logged "
                    f"in (at {offsets}), {outcome} (DEV-817)\n")


def vm_available() -> "str | None":
    """None when VM dispatch can proceed, else a human-actionable reason."""
    if shutil.which("tart") is None:
        return ("tart is not installed — brew trust cirruslabs/cli && "
                "brew install cirruslabs/cli/tart")
    if shutil.which("sshpass") is None:
        return "sshpass is not installed — brew install sshpass"
    listed = subprocess.run(["tart", "list"], capture_output=True, text=True)
    if listed.returncode != 0:
        return f"tart list failed: {listed.stderr.strip()}"
    if Config.VM_IMAGE not in listed.stdout:
        return (f"VM base image '{Config.VM_IMAGE}' is not pulled — run "
                f"`tart pull {Config.VM_IMAGE}` once (tens of GB) before "
                "dispatching these runs")
    return None


def _ssh_base(ip: str) -> list[str]:
    return ["sshpass", "-p", Config.VM_SSH_PASSWORD, "ssh", *_SSH_OPTS,
            f"{Config.VM_SSH_USER}@{ip}"]


def _package_cache_dir() -> "Path | None":
    """The configured warm SwiftPM cache, or None when there is nothing to push.

    An empty or missing directory is the same as unconfigured: pushing it would
    only create an empty tree in the guest and cost a round trip.
    """
    configured = Config.VM_PACKAGE_CACHE
    if not configured:
        return None
    cache = Path(configured).expanduser()
    try:
        if not cache.is_dir() or not any(cache.iterdir()):
            return None
    except OSError:
        return None
    return cache


# DEV-752: what a blown resolve budget actually means. The old message said
# "package resolution timed out", and twice that sent an agent hunting SwiftPM
# — once to a slow-link theory, once to SSH key material — when the cause was a
# foreground game starving the VM host. The subsystem named first is the one
# that gets investigated, so name the ones actually in doubt.
RESOLVE_TIMEOUT_GUIDANCE = (
    "This is an infrastructure failure on the runner host, NOT a verdict on the "
    "code under test and NOT evidence that the dependency graph is slow.\n"
    "On a healthy host this whole dispatch finishes in about 107s, so a blown "
    "resolve budget means one of:\n"
    "  - the host is starved (a foreground app competing for CPU/IO has taken "
    "a cache push from ~5s to minutes before now);\n"
    "  - the guest is unreachable or SSH into it is failing, which surfaces "
    "here because every in-guest step runs over SSH;\n"
    "  - the warm package cache is missing or stale, so the graph is being "
    "fetched over guest egress.\n"
    "The phase timings above say which. Raising the timeout is not the fix "
    "(DEV-752).\n"
)


def _cache_summary(cache: Path) -> str:
    """What the warm cache covers, in one line for the artifact (DEV-752).

    Run 44's diagnosis needed to know whether the push landed and whether it
    held the current pins, and neither was knowable without SSH to the Mac
    because the only record was this host's local log. The names come from the
    `checkouts/` subdirectory SwiftPM keeps under a cloned-packages path, or
    from the directory itself when it is laid out some other way.
    """
    root = cache / "checkouts" if (cache / "checkouts").is_dir() else cache
    try:
        names = sorted(p.name for p in root.iterdir() if not p.name.startswith("."))
    except OSError as exc:
        return f"unreadable ({exc})"
    if not names:
        return "empty"
    shown = ", ".join(names[:8])
    more = f" (+{len(names) - 8} more)" if len(names) > 8 else ""
    return f"{len(names)} package(s): {shown}{more}"


def _guest_sh(cmd: list[str], cwd: str) -> str:
    """One shell word per argument, run from *cwd* in the guest.

    shlex quoting keeps xcodebuild settings like
    ``OTHER_SWIFT_FLAGS=$(inherited) -disable-sandbox`` literal — the guest
    shell must hand them to xcodebuild, not expand ``$(inherited)`` itself.
    """
    return f"cd {shlex.quote(cwd)} && {shlex.join(cmd)}"


def _boot_log(path: Path) -> str:
    """Tail of `tart run`'s own output, for failure messages."""
    try:
        text = path.read_text().strip()
    except OSError:
        return ""
    if not text:
        return ""
    return "\n[tart run output]\n" + "\n".join(text.splitlines()[-20:])


# What ssh says when the host has no route to an address on a network it is
# directly attached to. On macOS that is Local Network privacy refusing the
# process, not a slow guest (DEV-996).
_NO_ROUTE = "No route to host"

_LOCAL_NETWORK_HINT = (
    "\n[vm] The guest has an address and this process has no route to it. On "
    "macOS that is Local Network privacy refusing the runner's Python, not a "
    "slow boot: allow it under System Settings > Privacy & Security > Local "
    "Network, then restart the runner. The permission belongs to one build of "
    "Python, so an upgrade of the interpreter needs it again "
    "(docs/MAC_RUNNER.md, \"Local Network permission\").")


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _wait_for_ssh(name: str, boot_proc: "subprocess.Popen",
                  boot_log: Path) -> str:
    deadline = time.monotonic() + Config.VM_BOOT_TIMEOUT
    ip = ""
    # Why the most recent probe failed. Without it every cause reads as a slow
    # boot: a runner that could not reach its own guest reported the same
    # timeout for a month (DEV-996).
    last_error = ""
    while time.monotonic() < deadline:
        if boot_proc.poll() is not None:
            raise VMError(
                f"tart run exited {boot_proc.returncode} before the guest "
                f"came up{_boot_log(boot_log)}")
        if not ip:
            probe = subprocess.run(["tart", "ip", name],
                                   capture_output=True, text=True)
            ip = probe.stdout.strip() if probe.returncode == 0 else ""
        if ip:
            # Early in boot the guest's TCP stack answers before sshd does,
            # so the probe can HANG rather than fail — seen on the first
            # real dispatch: connect succeeded, no banner, TimeoutExpired
            # escaped as a 500. A hung probe just means "not ready yet".
            try:
                ok = subprocess.run([*_ssh_base(ip), "true"],
                                    capture_output=True, text=True, timeout=15)
            except subprocess.TimeoutExpired:
                last_error = "the probe connected and hung for 15s"
                continue
            if ok.returncode == 0:
                return ip
            last_error = (_last_line(ok.stderr or "")
                          or f"ssh exited {ok.returncode} with no message")
        time.sleep(2)
    detail = f"; last ssh error: {last_error}" if last_error else ""
    hint = _LOCAL_NETWORK_HINT if _NO_ROUTE in last_error else ""
    raise VMError(
        f"guest not reachable over ssh within {Config.VM_BOOT_TIMEOUT}s "
        f"(CODING_MODEL_RUNNER_VM_BOOT_TIMEOUT); last ip={ip or '<none>'}"
        f"{detail}{hint}{_boot_log(boot_log)}")


# The runner is the only writer of this prefix, so a VM still carrying it
# once no run is in flight is by definition a leak (DEV-705).
VM_NAME_PREFIX = "cmr-"

# VM dispatch is serialised. tart has a system VM limit and discovering it by
# hitting it produces an opaque refusal at a DIFFERENT spec's dispatch, three
# seconds in, after that attempt already spent its context assembly and its
# write. One at a time is also simply what this host can do.
_VM_SLOT = threading.Lock()
_ACTIVE_VMS: set[str] = set()
_ACTIVE_LOCK = threading.Lock()


def list_runner_vms() -> "list[str]":
    """Every VM carrying the runner's prefix. Empty when tart cannot be read."""
    try:
        listed = subprocess.run(["tart", "list"], capture_output=True,
                                text=True, timeout=TEARDOWN_TIMEOUT)
    except Exception:
        logger.warning("tart list failed while looking for leaked VMs",
                       exc_info=True)
        return []
    if listed.returncode != 0:
        return []
    names = []
    for line in listed.stdout.splitlines()[1:]:
        cols = line.split()
        if len(cols) >= 2 and cols[1].startswith(VM_NAME_PREFIX):
            names.append(cols[1])
    return names


def sweep_leaked_vms(warnings: "list[str] | None" = None) -> "list[str]":
    """Reclaim runner VMs no live dispatch owns. Returns what was reclaimed.

    DEV-705: teardown is best-effort and a failed `tart delete` used to leak
    silently, so leaks accumulated until tart refused the next clone. Sweeping
    before claiming a slot means one bad teardown costs the NEXT run nothing
    instead of costing every run after it everything.

    Only VMs absent from _ACTIVE_VMS are touched, so a concurrent dispatch is
    never swept out from under itself.
    """
    with _ACTIVE_LOCK:
        active = set(_ACTIVE_VMS)
    leaked = [n for n in list_runner_vms() if n not in active]
    reclaimed = []
    for name in leaked:
        logger.warning("reclaiming leaked VM %s from an earlier run (DEV-705)",
                       name)
        _tart_quiet(["tart", "stop", name])
        if _tart_quiet(["tart", "delete", name]):
            reclaimed.append(name)
    if reclaimed and warnings is not None:
        warnings.append(
            f"[vm] reclaimed {len(reclaimed)} leaked VM(s) from an earlier "
            f"run before starting this one: {', '.join(reclaimed)}. A previous "
            "teardown did not complete (DEV-705).")
    return reclaimed


def _tart_quiet(argv: list[str]) -> bool:
    """Run a tart command, swallowing failure. True when it succeeded."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True,
                              timeout=TEARDOWN_TIMEOUT)
        return done.returncode == 0
    except Exception:
        logger.warning("%s failed", " ".join(argv), exc_info=True)
        return False


def _destroy(name: str, boot_proc: "subprocess.Popen | None",
             warnings: "list[str] | None" = None) -> None:
    """Best-effort, unconditional teardown — a leaked VM holds tens of GB.

    DEV-705: a teardown that fails now SAYS so on the response. The evidence
    used to live only in the Mac's log, on a host nobody is watching, and the
    first anyone knew of it was an unrelated spec dying on tart's VM limit.
    """
    stopped = _tart_quiet(["tart", "stop", name])
    if boot_proc is not None and boot_proc.poll() is None:
        boot_proc.kill()
    deleted = _tart_quiet(["tart", "delete", name])
    if deleted:
        return
    logger.error("tart delete %s failed — the VM is LEAKED; reclaim it with "
                 "`bash scripts/reclaim_tart_vms.sh --delete` (DEV-705)", name)
    if warnings is not None:
        warnings.append(
            f"[vm] teardown of {name} did not complete (stop "
            f"{'ok' if stopped else 'failed'}, delete failed) — the VM is "
            "leaked and will be reclaimed before the next dispatch. This is "
            "an infrastructure fault, not a fault in the code under test "
            "(DEV-705).")


def run_tests_in_vm(worktree: Path, resolve_cmd: "list[str] | None",
                    cmd: list[str], *, timeout: int,
                    resolve_timeout: int,
                    min_test_budget: int = 0,
                    warnings: "list[str] | None" = None
                    ) -> "tuple[int | None, str]":
    """Run one test dispatch inside a throwaway VM; ALWAYS destroys it.

    Returns (exit_code, combined_output). exit_code None means the VM
    infrastructure failed or the budget ran out — not a test verdict.

    DEV-705: dispatch is serialised on _VM_SLOT and leaked VMs from earlier
    runs are swept before the clone, so this never discovers tart's system
    limit the hard way. Anything appended to *warnings* reaches the response
    as an infrastructure note rather than being read as the attempt's fault.
    """
    if not _VM_SLOT.acquire(timeout=VM_SLOT_TIMEOUT):
        # Refusing outright beats queueing behind a run whose budget we cannot
        # see, and beats letting tart refuse us with a message that names two
        # VM ids and no remedy.
        return None, (
            f"[vm] another VM dispatch has held the single VM slot for more "
            f"than {VM_SLOT_TIMEOUT}s — refusing to start a second one. This "
            "is an infrastructure limit on the runner host, not a fault in "
            "the code under test (DEV-705).")
    name = f"{VM_NAME_PREFIX}{uuid.uuid4().hex[:12]}"
    boot_proc: "subprocess.Popen | None" = None
    boot_log: "Path | None" = None
    deadline = time.monotonic() + timeout
    resolve_output = ""
    # DEV-752: everything the reader needs to tell an infrastructure failure
    # from a code failure, carried in the ARTIFACT rather than this host's log.
    # Run 44 was diagnosed from exactly these numbers — cache push 4.8s on a
    # healthy host, 4m31s while a game held the foreground — and they existed
    # only in the Mac's own log, so two agents built two wrong mechanisms from
    # the artifact text instead. A starved host has a shape; show it.
    notes = ""
    phases: "list[tuple[str, float]]" = []

    def _mark(name: str, started: float) -> None:
        phases.append((name, time.monotonic() - started))

    def _report() -> str:
        if not phases:
            return notes
        line = ", ".join(f"{n} {d:.1f}s" for n, d in phases)
        return f"[vm] phases: {line}\n{notes}"
    # Discarding `tart run`'s log on an infrastructure failure throws away the
    # only account of what the guest was doing. Cleared once the test itself
    # returns a verdict; every other exit keeps the log and says where it is.
    keep_boot_log = True
    try:
        sweep_leaked_vms(warnings)
        t_boot = time.monotonic()
        with _ACTIVE_LOCK:
            _ACTIVE_VMS.add(name)
        clone = subprocess.run(["tart", "clone", Config.VM_IMAGE, name],
                               capture_output=True, text=True,
                               timeout=CLONE_TIMEOUT)
        if clone.returncode != 0:
            return None, (f"[vm] tart clone '{Config.VM_IMAGE}' failed: "
                          f"{clone.stderr.strip()}")
        # tart run's own output is the ONLY explanation when a guest fails to
        # come up; discarding it leaves a 300 s timeout with no cause (seen
        # on the first launchd deploy). Kept on disk so the failure message
        # can quote it.
        boot_log = Path(tempfile.gettempdir()) / f"{name}-tart-run.log"
        with open(boot_log, "w") as boot_out:
            boot_proc = subprocess.Popen(
                ["tart", "run", name, "--no-graphics"],
                stdout=boot_out, stderr=subprocess.STDOUT)
        try:
            ip = _wait_for_ssh(name, boot_proc, boot_log)
        except VMError as e:
            return None, f"[vm] {e}"
        logger.info("vm %s up at %s", name, ip)
        ready_at = time.monotonic()
        _mark("boot", t_boot)

        t_sync = time.monotonic()
        sync, note = _rsync_to_guest(
            ["sshpass", "-p", Config.VM_SSH_PASSWORD, "rsync", "-a", "--delete",
             "-e", "ssh " + " ".join(_SSH_OPTS),
             f"{worktree}/", f"{Config.VM_SSH_USER}@{ip}:{GUEST_WORKTREE}/"],
            ready_at, "worktree sync")
        notes += note
        if sync.returncode != 0:
            return None, note + f"[vm] worktree sync failed: {sync.stderr.strip()}"
        _mark("sync", t_sync)

        # A warm clone cache, when one is configured, so resolution reads from
        # disk instead of re-fetching the graph over slow guest egress
        # (DEV-721). Non-fatal by the same reasoning as resolution itself: a
        # cache that fails to copy costs speed, not correctness — the guest
        # falls back to fetching, which is what it did before this existed.
        cache = _package_cache_dir()
        if cache is None:
            notes += ("[vm] no warm SwiftPM cache configured — the guest "
                      "resolves the whole graph over its own egress "
                      "(set CODING_MODEL_RUNNER_VM_PACKAGE_CACHE)\n")
        else:
            covers = _cache_summary(cache)
            t_cache = time.monotonic()
            pushed, note = _rsync_to_guest(
                ["sshpass", "-p", Config.VM_SSH_PASSWORD, "rsync", "-a",
                 "-e", "ssh " + " ".join(_SSH_OPTS),
                 f"{cache}/",
                 f"{Config.VM_SSH_USER}@{ip}:{GUEST_PKG_CACHE}/"],
                ready_at, "package cache push")
            notes += note
            if pushed.returncode != 0:
                logger.warning("package cache push failed (resolving from the "
                               "network instead): %s", pushed.stderr.strip())
                notes += ("[vm] warm SwiftPM cache push FAILED, resolving from "
                          f"the network instead: {pushed.stderr.strip()}\n")
            else:
                logger.info("pushed warm package cache from %s (%s)", cache, covers)
                notes += f"[vm] warm SwiftPM cache pushed from {cache} — {covers}\n"
            _mark("cache push", t_cache)

        if resolve_cmd is not None:
            # Same contract as the host pre-step (DEV-294): a failed resolve
            # is non-fatal — the build may succeed from what the worktree
            # already carries — but it must be visible in the output.
            t_resolve = time.monotonic()
            try:
                rr = subprocess.run(
                    [*_ssh_base(ip), _guest_sh(resolve_cmd, GUEST_WORKTREE)],
                    capture_output=True, text=True, timeout=resolve_timeout)
                if rr.returncode != 0:
                    logger.warning("in-vm package resolution exited %d",
                                   rr.returncode)
                    resolve_output = (
                        "[package resolution failed — the build may fail "
                        f"for this reason]\n{rr.stdout}\n{rr.stderr}\n\n")
            except subprocess.TimeoutExpired:
                # DEV-752: fatal, unlike a non-zero exit. Nothing resolved, so
                # the build can only fail slowly and report nothing; starting it
                # spends the test budget to reach a gate with no verdict. Run 44
                # did exactly that. None means infrastructure, not a verdict.
                logger.error("in-vm resolve step exceeded its %ds budget — "
                             "failing the dispatch rather than starting a "
                             "doomed test", resolve_timeout)
                _mark("resolve", t_resolve)
                return None, _report() + (
                    f"\n[resolve step exceeded its {resolve_timeout}s budget "
                    "— no test was run]\n\n" + RESOLVE_TIMEOUT_GUIDANCE)
            _mark("resolve", t_resolve)

        remaining = deadline - time.monotonic()
        if remaining < max(1, min_test_budget):
            # DEV-752: the same refusal one step later. A test started with
            # less than its floor cannot finish, and the timeout it returns
            # reads as the code's fault rather than the overhead's.
            return None, _report() + resolve_output + (
                f"[only {max(0, int(remaining))}s of the {timeout}s budget "
                f"remained after boot, sync and resolve — below the "
                f"{min_test_budget}s floor, so no test was started]\n\n"
                "This is an infrastructure failure on the runner host, not a "
                "verdict on the code under test (DEV-752): warm the SwiftPM "
                "cache, or raise the framework timeout.\n")
        t_test = time.monotonic()
        try:
            tr = subprocess.run(
                [*_ssh_base(ip), _guest_sh(cmd, GUEST_WORKTREE)],
                capture_output=True, text=True, timeout=remaining)
        except subprocess.TimeoutExpired as e:
            def _text(x: "bytes | str | None") -> str:
                return x.decode() if isinstance(x, bytes) else (x or "")
            return None, (_report() + resolve_output +
                          f"Tests timed out after {timeout}s\n"
                          f"{_text(e.stdout)}\n{_text(e.stderr)}")
        # ssh propagates the remote command's exit status; 255 is ssh's OWN
        # transport failure, which would otherwise masquerade as a test fail.
        if tr.returncode == 255:
            return None, (_report() + resolve_output + "[vm] ssh transport failed "
                          f"mid-run\n{tr.stdout}\n{tr.stderr}")
        keep_boot_log = False
        _mark("test", t_test)
        return tr.returncode, (_report() + resolve_output + (tr.stdout or "") + "\n" +
                               (tr.stderr or ""))
    finally:
        try:
            _destroy(name, boot_proc, warnings)
            if boot_log is not None:
                if keep_boot_log:
                    logger.warning(
                        "dispatch failed before a test verdict — kept tart "
                        "run log at %s", boot_log)
                else:
                    boot_log.unlink(missing_ok=True)
        finally:
            # Drop ownership before releasing the slot, so the next dispatch's
            # sweep sees this VM as reclaimable if teardown left it behind.
            with _ACTIVE_LOCK:
                _ACTIVE_VMS.discard(name)
            _VM_SLOT.release()
