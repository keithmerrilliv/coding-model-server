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
password ever enters the VM. A warm test run in the guest beat the host
baseline.

Every step inside the guest goes through `tart exec`, which reaches the Tart
Guest Agent the Cirrus images ship over the VM's own channel, not its network
address. ssh to the guest's bridge address needs macOS Local Network
permission for the runner's interpreter, which is granted per build of
Homebrew's Python and lost at every upgrade of it, with no prompt from a
launchd job: twice that stopped every VM run on the MacBook Pro (DEV-996,
DEV-1097). The agent also runs commands as the guest's logged-in user, inside
its Aqua session. Measured on 2026-12-18: the agent answers about 4 s after
boot, and a 411 MB worktree streams in as a tar archive in about 2 s.

The base image must be pulled once by the operator (`tart pull <image>`,
tens of GB) — this module never pulls, so a run can't stall on an 80 GB
download.
"""
from __future__ import annotations

import logging
import re
import shlex
import shutil
import subprocess
import threading
import tempfile
import time
import uuid
from pathlib import Path

from . import failures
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

# Bounds for the non-test stages. The test step itself runs under the
# request's own timeout budget.
CLONE_TIMEOUT = 300
SYNC_TIMEOUT = 600
TEARDOWN_TIMEOUT = 60
# How long a dispatch waits for the single VM slot before refusing.
VM_SLOT_TIMEOUT = 30


class VMError(RuntimeError):
    pass


def _push_to_guest(name: str, source: Path,
                   dest: str) -> "subprocess.CompletedProcess":
    """Copy *source*'s contents to *dest* in the guest, as one tar stream.

    The guest is fresh, so there is nothing to delete or to diff against: a
    plain archive does what rsync did, faster. macOS metadata and extended
    attributes stay out, as they did with rsync without -X. pipefail makes a
    failure on either side of the pipe fail the copy.
    """
    unpack = f"mkdir -p {shlex.quote(dest)} && tar -C {shlex.quote(dest)} -xf -"
    script = (
        "set -o pipefail; "
        f"tar --no-xattrs --no-mac-metadata -C {shlex.quote(str(source))} -cf - . "
        f"| tart exec -i {shlex.quote(name)} /bin/sh -c {shlex.quote(unpack)}")
    return subprocess.run(["/bin/bash", "-c", script], capture_output=True,
                          text=True, timeout=SYNC_TIMEOUT)


def vm_available() -> "str | None":
    """None when VM dispatch can proceed, else a human-actionable reason."""
    if shutil.which("tart") is None:
        return ("tart is not installed — brew trust openai/tools && "
                "brew install openai/tools/tart")
    listed = subprocess.run(["tart", "list"], capture_output=True, text=True)
    if listed.returncode != 0:
        return f"tart list failed: {listed.stderr.strip()}"
    if Config.VM_IMAGE not in listed.stdout:
        return (f"VM base image '{Config.VM_IMAGE}' is not pulled — run "
                f"`tart pull {Config.VM_IMAGE}` once (tens of GB) before "
                "dispatching these runs")
    return None


def _guest_exec(name: str, script: str) -> list[str]:
    """Run *script* in the guest through its agent, under zsh as ssh did.

    The agent runs it as the logged-in user with HOME set; tart passes the
    command's exit status through.
    """
    return ["tart", "exec", name, "/bin/zsh", "-c", script]


# How tart says that it, not the command in the guest, failed: the VM is gone
# or its agent stopped answering. Anything else non-zero is the command's own
# exit status, and a test verdict.
_TART_TRANSPORT_MARKERS = ("the specified vm", "guest agent", "rpc error",
                           "grpc", "failed to connect to the vm")


def _transport_failed(result: "subprocess.CompletedProcess") -> bool:
    if result.returncode == 0:
        return False
    tail = _last_line(result.stderr or "").lower()
    return any(marker in tail for marker in _TART_TRANSPORT_MARKERS)


# A test that never ends leaves nothing in xcodebuild's output, not even its
# name (DEV-1207). So shortly before the time runs out, `sample` records what
# each process that hosts tests is doing; the frames with a source line inside
# a test bundle name the test and the line it is stuck on. It has to look
# before the limit: the timeout ends xcodebuild and the app goes with it.
HANG_PROBE_BEFORE_S = 20
TESTS_HUNG_MARKER = "[tests hung]"
_HANG_PROBE_SCRIPT = (
    "ps -axo pid=,comm= | awk '/\\/dd\\/Build\\/Products\\/|\\/usr\\/bin\\/xctest$"
    "|\\/CoreSimulator\\/Devices\\/.*[.]app\\// {print $1}' | head -4 | "
    "while read p; do sample $p 2 -file /dev/stdout 2>/dev/null; done")
_TEST_IMAGE_RE = re.compile(r"/([^/\s]+)\.xctest/")
_SAMPLE_FRAME_RE = re.compile(
    r"^[\s+!:|]*\d+\s+(?P<func>\S.*?)\s+\(in (?P<image>[^)]+)\).*\]\s+"
    r"(?P<at>\S+\.swift:[1-9]\d*)\s*$", re.MULTILINE)


def _stuck_in(sample: str) -> "list[str]":
    """"test at File.swift:12" for each frame of *sample* inside a test bundle."""
    bundles = set(_TEST_IMAGE_RE.findall(sample))
    return list(dict.fromkeys(
        f"{m['func']} at {m['at']}" for m in _SAMPLE_FRAME_RE.finditer(sample)
        if m["image"] in bundles))[:5]


def _describe_hang(name: str) -> str:
    """What the guest's tests are stuck in, as lines for the output; "" if unknown."""
    try:
        seen = subprocess.run(_guest_exec(name, _HANG_PROBE_SCRIPT),
                              capture_output=True, text=True,
                              timeout=HANG_PROBE_BEFORE_S)
    except (subprocess.TimeoutExpired, OSError) as e:
        logger.warning("could not look at the hanging tests: %s", e)
        return ""
    stuck = _stuck_in(seen.stdout or "")
    if not stuck:
        return ""
    return (f"{TESTS_HUNG_MARKER} the build finished and a test was still "
            "running when the time ran out:\n"
            + "".join(f"  {s}\n" for s in stuck))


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
    "  - the guest is unreachable: its agent is not answering `tart exec`, "
    "which surfaces here because every in-guest step runs through it;\n"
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


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _wait_for_guest(name: str, boot_proc: "subprocess.Popen",
                    boot_log: Path) -> None:
    """Return once the guest's agent runs a command; raise VMError if it never
    does within the boot budget."""
    deadline = time.monotonic() + Config.VM_BOOT_TIMEOUT
    # Why the most recent probe failed. Without it every cause reads as a slow
    # boot: a runner that could not reach its own guest reported the same
    # timeout for a month (DEV-996).
    last_error = ""
    while time.monotonic() < deadline:
        if boot_proc.poll() is not None:
            raise VMError(
                f"tart run exited {boot_proc.returncode} before the guest "
                f"came up{_boot_log(boot_log)}")
        # Before the agent starts, a probe can hang as well as fail. A hung
        # probe just means "not ready yet", never an escaped TimeoutExpired.
        try:
            ok = subprocess.run(["tart", "exec", name, "true"],
                                capture_output=True, text=True, timeout=15)
        except subprocess.TimeoutExpired:
            last_error = "the probe hung for 15s"
            continue
        if ok.returncode == 0:
            return
        last_error = (_last_line(ok.stderr or "")
                      or f"tart exec exited {ok.returncode} with no message")
        time.sleep(2)
    detail = f"; last tart exec error: {last_error}" if last_error else ""
    raise VMError(
        f"guest not reachable through tart exec within "
        f"{Config.VM_BOOT_TIMEOUT}s (CODING_MODEL_RUNNER_VM_BOOT_TIMEOUT)"
        f"{detail}. The image must run the Tart Guest Agent, as the Cirrus "
        f"images do{_boot_log(boot_log)}")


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
            _wait_for_guest(name, boot_proc, boot_log)
        except VMError as e:
            return None, f"[vm] {e}"
        logger.info("vm %s up", name)
        _mark("boot", t_boot)

        t_sync = time.monotonic()
        sync = _push_to_guest(name, worktree, GUEST_WORKTREE)
        if sync.returncode != 0:
            return None, f"[vm] worktree sync failed: {sync.stderr.strip()}"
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
            pushed = _push_to_guest(name, cache, GUEST_PKG_CACHE)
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
                    _guest_exec(name, _guest_sh(resolve_cmd, GUEST_WORKTREE)),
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
        hang: "list[str]" = []
        probe = threading.Timer(max(0.0, remaining - HANG_PROBE_BEFORE_S),
                                lambda: hang.append(_describe_hang(name)))
        probe.daemon = True
        probe.start()
        try:
            tr = subprocess.run(
                _guest_exec(name, _guest_sh(cmd, GUEST_WORKTREE)),
                capture_output=True, text=True, timeout=remaining)
        except subprocess.TimeoutExpired as e:
            def _text(x: "bytes | str | None") -> str:
                return x.decode() if isinstance(x, bytes) else (x or "")
            probe.join(timeout=HANG_PROBE_BEFORE_S)
            return None, (_report() + resolve_output +
                          f"Tests timed out after {timeout}s\n"
                          f"{''.join(hang)}"
                          f"{_text(e.stdout)}\n{_text(e.stderr)}")
        finally:
            probe.cancel()
        # tart passes the command's exit status through, so tart's OWN failure
        # (the VM or its agent gone mid-run) would otherwise masquerade as a
        # test fail. It is told apart by what tart says.
        if _transport_failed(tr):
            return None, (_report() + resolve_output + "[vm] tart exec transport "
                          f"failed mid-run\n{tr.stdout}\n{tr.stderr}")
        keep_boot_log = False
        _mark("test", t_test)
        why = ""
        if tr.returncode != 0 and failures.BUNDLE in cmd:
            why = failures.why(lambda read: subprocess.run(
                _guest_exec(name, _guest_sh(read, GUEST_WORKTREE)),
                capture_output=True, text=True, timeout=failures.READ_TIMEOUT), GUEST_WORKTREE)
        return tr.returncode, (_report() + resolve_output + (tr.stdout or "") + "\n" +
                               (tr.stderr or "") + (f"\n{why}\n" if why else ""))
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
