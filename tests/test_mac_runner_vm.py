"""mac_runner.vm: the throwaway-VM lifecycle around a test dispatch (DEV-422).

Everything is faked at the vm module's subprocess seam — no tart, VM or
network is touched, so these run on Linux CI. The load-bearing contract is
teardown: a leaked VM holds tens of GB, so `tart stop` + `tart delete` must
run on EVERY exit path, success or not.
"""
import subprocess
import types


from mac_runner import vm
from mac_runner.config import Config


class _FakeBootProc:
    """Stands in for the `tart run` Popen: alive until killed."""

    def __init__(self, calls):
        self._calls = calls
        self.returncode = None

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = -9
        self._calls.append(["<kill tart-run>"])


def _wire(monkeypatch, behave):
    """Route vm's subprocess through *behave*(cmd) and record every command.

    behave returns a CompletedProcess (or raises); unhandled commands get a
    default rc-0 result.
    """
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        result = behave(cmd)
        if result is not None:
            return result
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def fake_popen(cmd, **kw):
        calls.append(cmd)
        return _FakeBootProc(calls)

    monkeypatch.setattr(vm, "subprocess", types.SimpleNamespace(
        run=fake_run,
        Popen=fake_popen,
        TimeoutExpired=subprocess.TimeoutExpired,
        DEVNULL=subprocess.DEVNULL,
        STDOUT=subprocess.STDOUT,
    ))
    return calls


def _happy(cmd):
    """Default behavior: everything succeeds, the guest answers at an IP."""
    if cmd[:2] == ["tart", "ip"]:
        return subprocess.CompletedProcess(cmd, 0, stdout="192.0.2.21\n", stderr="")
    if "xcodebuild test" in cmd[-1]:
        return subprocess.CompletedProcess(cmd, 0, stdout="guest tests ok", stderr="")
    return None


def _dispatch(tmp_path):
    return vm.run_tests_in_vm(
        tmp_path,
        ["xcodebuild", "-resolvePackageDependencies", "-scheme", "Demo"],
        ["xcodebuild", "test", "-scheme", "Demo"],
        timeout=600, resolve_timeout=300,
    )


def _teardown_calls(calls):
    return [c for c in calls if c[:2] in (["tart", "stop"], ["tart", "delete"])]


def test_success_path_runs_and_destroys_the_vm(tmp_path, monkeypatch):
    calls = _wire(monkeypatch, _happy)

    exit_code, output = _dispatch(tmp_path)

    assert exit_code == 0
    assert "guest tests ok" in output
    stages = [c[0] for c in calls]
    assert stages.count("tart") >= 4, calls  # clone, run, ip, stop, delete
    torn = _teardown_calls(calls)
    assert [c[:2] for c in torn] == [["tart", "stop"], ["tart", "delete"]]
    # the worktree went to the guest as a tar stream, resolve ran before the test
    joined = [" ".join(c) for c in calls]
    assert any("tart exec -i" in j and vm.GUEST_WORKTREE in j for j in joined)
    # and nothing reached the guest over ssh (DEV-1097)
    assert not any("ssh" in c[0] for c in calls if c), calls
    resolve_i = next(i for i, j in enumerate(joined) if "resolvePackageDependencies" in j)
    test_i = next(i for i, j in enumerate(joined) if "xcodebuild test" in j)
    assert resolve_i < test_i


def test_vm_is_destroyed_when_the_test_step_times_out(tmp_path, monkeypatch):
    def behave(cmd):
        if "xcodebuild test" in cmd[-1]:
            raise subprocess.TimeoutExpired(cmd, 600)
        return _happy(cmd)

    calls = _wire(monkeypatch, behave)

    exit_code, output = _dispatch(tmp_path)

    assert exit_code is None
    assert "timed out" in output
    assert len(_teardown_calls(calls)) == 2, (
        "a timed-out run must still stop and delete its VM — a leak here "
        "costs tens of GB per occurrence")


def test_hung_probe_means_not_ready_yet_not_a_crash(tmp_path, monkeypatch):
    """Early in boot the readiness probe can hang and hit its own timeout.
    Seen on the first real dispatch: the TimeoutExpired escaped
    run_tests_in_vm entirely and the endpoint 500ed. A hung probe is just
    'keep waiting'."""
    state = {"probes": 0}

    def behave(cmd):
        if cmd[-1] == "true":
            state["probes"] += 1
            if state["probes"] < 3:
                raise subprocess.TimeoutExpired(cmd, 15)
        return _happy(cmd)

    monkeypatch.setattr(vm.time, "sleep", lambda s: None)
    calls = _wire(monkeypatch, behave)

    exit_code, output = _dispatch(tmp_path)

    assert exit_code == 0, output
    assert state["probes"] == 3
    assert len(_teardown_calls(calls)) == 2


def test_vm_is_destroyed_when_the_guest_never_comes_up(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "VM_BOOT_TIMEOUT", 0)
    calls = _wire(monkeypatch, _happy)

    exit_code, output = _dispatch(tmp_path)

    assert exit_code is None
    assert "not reachable" in output
    assert len(_teardown_calls(calls)) == 2


def _boot_window(monkeypatch, probes):
    """Let the boot wait run for exactly *probes* trips round its loop.

    The wait reads the clock once for its deadline and once per trip, and
    sleeps between probes; both are replaced, so no test waits.
    """
    ticks = iter(range(10_000))
    monkeypatch.setattr(Config, "VM_BOOT_TIMEOUT", probes)
    monkeypatch.setattr(vm.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(vm.time, "sleep", lambda s: None)


def _refusing(message, rc=1):
    def behave(cmd):
        if cmd[:2] == ["tart", "exec"] and cmd[-1] == "true":
            return subprocess.CompletedProcess(cmd, rc, stdout="", stderr=message)
        return _happy(cmd)
    return behave


def test_the_readiness_probe_is_tart_exec_not_ssh(tmp_path, monkeypatch):
    """DEV-1097: ssh to the guest's bridge address needs macOS Local Network
    permission for the runner's Python, which every Homebrew upgrade of it
    revokes with no prompt from a launchd job. The agent's channel needs none."""
    calls = _wire(monkeypatch, _happy)

    exit_code, _ = _dispatch(tmp_path)

    assert exit_code == 0
    probes = [c for c in calls if c[-1:] == ["true"]]
    assert probes and all(c[:2] == ["tart", "exec"] for c in probes), probes
    assert not [c for c in calls if c[:2] == ["tart", "ip"]]


def test_a_guest_whose_agent_never_answers_says_what_tart_said(
        tmp_path, monkeypatch):
    """Every cause used to read as a slow boot (DEV-996). The failure keeps the
    last probe's own message, and names the agent the image must run."""
    _boot_window(monkeypatch, probes=3)
    calls = _wire(monkeypatch, _refusing(
        "Warning: something earlier\n"
        "Error: failed to connect to the guest agent\n"))

    exit_code, output = _dispatch(tmp_path)

    assert exit_code is None
    assert "not reachable through tart exec" in output
    assert "last tart exec error: Error: failed to connect to the guest agent" in output
    assert "something earlier" not in output
    assert "Tart Guest Agent" in output
    assert len(_teardown_calls(calls)) == 2


def test_a_probe_that_only_ever_hangs_says_so(tmp_path, monkeypatch):
    def behave(cmd):
        if cmd[-1] == "true":
            raise subprocess.TimeoutExpired(cmd, 15)
        return _happy(cmd)

    _boot_window(monkeypatch, probes=3)
    _wire(monkeypatch, behave)

    exit_code, output = _dispatch(tmp_path)

    assert exit_code is None
    assert "last tart exec error: the probe hung for 15s" in output


def test_clone_failure_reports_tarts_stderr(tmp_path, monkeypatch):
    def behave(cmd):
        if cmd[:2] == ["tart", "clone"]:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="no such image")
        return _happy(cmd)

    _wire(monkeypatch, behave)

    exit_code, output = _dispatch(tmp_path)

    assert exit_code is None
    assert "no such image" in output


def test_tart_transport_failure_is_not_a_test_verdict(tmp_path, monkeypatch):
    """tart passes the command's exit status through, so its own failure (the
    VM or its agent gone mid-run) would read as 'the tests failed' when nothing
    finished. It is told apart by what tart says."""
    def behave(cmd):
        if "xcodebuild test" in cmd[-1]:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="Error: rpc error: code = Unavailable\n")
        return _happy(cmd)

    _wire(monkeypatch, behave)

    exit_code, output = _dispatch(tmp_path)

    assert exit_code is None
    assert "tart exec transport failed" in output


def test_a_failing_test_run_is_a_verdict(tmp_path, monkeypatch):
    """xcodebuild's own non-zero exit, with its own output, is the verdict."""
    def behave(cmd):
        if "xcodebuild test" in cmd[-1]:
            return subprocess.CompletedProcess(
                cmd, 65, stdout="** TEST FAILED **", stderr="Testing failed:\n")
        return _happy(cmd)

    _wire(monkeypatch, behave)

    exit_code, output = _dispatch(tmp_path)

    assert exit_code == 65
    assert "TEST FAILED" in output


def test_failed_in_vm_resolution_is_surfaced_not_fatal(tmp_path, monkeypatch):
    """Same contract as the host pre-step (DEV-294): the build may still
    succeed, but the resolution failure must be visible in the output."""
    def behave(cmd):
        if "resolvePackageDependencies" in cmd[-1]:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="no network in guest")
        return _happy(cmd)

    _wire(monkeypatch, behave)

    exit_code, output = _dispatch(tmp_path)

    assert exit_code == 0
    assert "package resolution failed" in output
    assert "no network in guest" in output
    assert "guest tests ok" in output


def test_guest_command_keeps_inherited_literal():
    """The guest shell must hand OTHER_SWIFT_FLAGS=$(inherited) to xcodebuild
    verbatim — expanding $(inherited) as a command substitution would run
    `inherited` and clobber the setting."""
    sh = vm._guest_sh(
        ["xcodebuild", "test", "OTHER_SWIFT_FLAGS=$(inherited) -disable-sandbox"],
        vm.GUEST_WORKTREE)
    assert "'OTHER_SWIFT_FLAGS=$(inherited) -disable-sandbox'" in sh
    assert sh.startswith(f"cd {vm.GUEST_WORKTREE} && ")


def test_guest_commands_run_through_the_agent_under_zsh():
    """As ssh did: the logged-in user's zsh runs the one script, in the guest."""
    argv = vm._guest_exec("cmr-abc", "cd /Users/admin/work && xcodebuild test")
    assert argv == ["tart", "exec", "cmr-abc", "/bin/zsh", "-c",
                    "cd /Users/admin/work && xcodebuild test"]


def test_a_push_is_one_tar_stream_that_fails_if_either_side_fails(tmp_path):
    """pipefail, or a tar that died on the host side would still exit 0 on the
    guest side and the sync would 'succeed' with half a worktree."""
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    real = vm.subprocess
    vm.subprocess = types.SimpleNamespace(run=fake_run)
    try:
        vm._push_to_guest("cmr-abc", tmp_path, vm.GUEST_WORKTREE)
    finally:
        vm.subprocess = real
    shell, flag, script = seen["cmd"]
    assert (shell, flag) == ("/bin/bash", "-c")
    assert script.startswith("set -o pipefail; ")
    assert f"-C {tmp_path} -cf - ." in script
    assert "--no-xattrs --no-mac-metadata" in script
    assert "| tart exec -i cmr-abc /bin/sh -c" in script
    assert f"tar -C {vm.GUEST_WORKTREE} -xf -" in script


def test_vm_available_names_the_missing_prerequisite(monkeypatch):
    monkeypatch.setattr(vm.shutil, "which", lambda name: None)
    reason = vm.vm_available()
    assert reason is not None and "tart" in reason


def test_vm_available_requires_the_image_to_be_pulled(monkeypatch):
    monkeypatch.setattr(vm.shutil, "which", lambda name: f"/usr/local/bin/{name}")
    monkeypatch.setattr(vm, "subprocess", types.SimpleNamespace(
        run=lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 0, stdout="Source Name\nlocal something-else\n", stderr=""),
        TimeoutExpired=subprocess.TimeoutExpired,
    ))
    reason = vm.vm_available()
    assert reason is not None and "tart pull" in reason, (
        "clone would otherwise trigger a mid-run multi-GB image download")


def _boot_logs(d):
    return sorted(p.name for p in d.glob("*-tart-run.log"))


def test_boot_log_is_discarded_once_the_tests_return_a_verdict(
        tmp_path, monkeypatch):
    """A run that reached a verdict explains itself through the test output,
    so `tart run`'s log is noise and gets cleaned up."""
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(vm.tempfile, "gettempdir", lambda: str(logs))
    _wire(monkeypatch, _happy)

    exit_code, _ = _dispatch(tmp_path)

    assert exit_code == 0
    assert _boot_logs(logs) == []


def test_boot_log_survives_a_dispatch_that_never_reached_a_verdict(
        tmp_path, monkeypatch, caplog):
    """`tart run`'s output is the only account of what the guest was doing.
    Deleting it on an infrastructure failure leaves the next investigation
    with a character count and nothing else (spec_c8606c0c)."""
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(vm.tempfile, "gettempdir", lambda: str(logs))

    def behave(cmd):
        if "xcodebuild test" in cmd[-1]:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="Error: the specified VM \"cmr-x\" does not exist\n")
        return _happy(cmd)

    _wire(monkeypatch, behave)

    with caplog.at_level("WARNING"):
        exit_code, output = _dispatch(tmp_path)

    assert exit_code is None
    assert "tart exec transport failed" in output
    kept = _boot_logs(logs)
    assert len(kept) == 1, kept
    # The path is useless if the operator cannot find it.
    assert any(kept[0] in r.getMessage() for r in caplog.records), caplog.text


def _push_calls(calls):
    return [c for c in calls if c[:2] == ["/bin/bash", "-c"] and "tart exec -i" in c[-1]]


def test_no_package_cache_configured_means_no_push_and_no_flag(
        tmp_path, monkeypatch):
    """The default is the old behavior exactly: the guest resolves from the
    network and xcodebuild is left on its own DerivedData path."""
    monkeypatch.setattr(Config, "VM_PACKAGE_CACHE", "")
    calls = _wire(monkeypatch, _happy)

    exit_code, _ = _dispatch(tmp_path)

    assert exit_code == 0
    # Only the worktree push, no cache push.
    assert len(_push_calls(calls)) == 1, _push_calls(calls)


def test_configured_package_cache_is_pushed_before_resolution(
        tmp_path, monkeypatch):
    """Resolution must find the warm cache already on disk, so the push has to
    land before the resolve step runs (DEV-721)."""
    cache = tmp_path / "pkgcache"
    cache.mkdir()
    (cache / "repositories").write_text("warm")
    monkeypatch.setattr(Config, "VM_PACKAGE_CACHE", str(cache))
    calls = _wire(monkeypatch, _happy)

    exit_code, _ = _dispatch(tmp_path)

    assert exit_code == 0
    joined = [" ".join(c) for c in calls]
    push_i = next(i for i, j in enumerate(joined)
                  if "tart exec -i" in j and vm.GUEST_PKG_CACHE in j)
    resolve_i = next(i for i, j in enumerate(joined)
                     if "resolvePackageDependencies" in j)
    assert push_i < resolve_i, joined


def test_an_empty_cache_directory_is_not_pushed(tmp_path, monkeypatch):
    """An empty tree would cost a round trip and warm nothing."""
    cache = tmp_path / "pkgcache"
    cache.mkdir()
    monkeypatch.setattr(Config, "VM_PACKAGE_CACHE", str(cache))
    calls = _wire(monkeypatch, _happy)

    exit_code, _ = _dispatch(tmp_path)

    assert exit_code == 0
    assert len(_push_calls(calls)) == 1, _push_calls(calls)


def test_a_failed_cache_push_costs_speed_not_the_run(tmp_path, monkeypatch):
    """Same contract as resolution itself: without the cache the guest fetches
    from the network, which is what it did before the cache existed."""
    cache = tmp_path / "pkgcache"
    cache.mkdir()
    (cache / "repositories").write_text("warm")
    monkeypatch.setattr(Config, "VM_PACKAGE_CACHE", str(cache))

    def behave(cmd):
        if cmd[:2] == ["/bin/bash", "-c"] and vm.GUEST_PKG_CACHE in cmd[-1]:
            return subprocess.CompletedProcess(
                cmd, 11, stdout="", stderr="guest disk full")
        return _happy(cmd)

    calls = _wire(monkeypatch, behave)

    exit_code, output = _dispatch(tmp_path)

    assert exit_code == 0
    assert "guest tests ok" in output
    # The test still ran despite the push failing.
    assert any("xcodebuild test" in " ".join(c) for c in calls)


def test_a_worktree_sync_failure_fails_at_once_as_infrastructure(
        tmp_path, monkeypatch):
    """No retry: with no ssh login there is no auth race to wait out (DEV-817's
    reason is gone), and a full disk is not going to clear. The failure keeps
    DEV-705's phrase, so the classifier calls it infrastructure."""
    slept = []
    monkeypatch.setattr(vm.time, "sleep", slept.append)

    def behave(cmd):
        if cmd[:2] == ["/bin/bash", "-c"] and vm.GUEST_WORKTREE in cmd[-1]:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="tar: Write error: No space left on device\n")
        return _happy(cmd)

    calls = _wire(monkeypatch, behave)

    exit_code, output = _dispatch(tmp_path)

    assert exit_code is None
    assert "[vm] worktree sync failed: tar: Write error: No space left on device" in output
    assert len([c for c in _push_calls(calls) if vm.GUEST_WORKTREE in c[-1]]) == 1
    assert slept == []
    assert not [c for c in calls if "xcodebuild test" in c[-1]]
    assert [c[:2] for c in _teardown_calls(calls)] == [
        ["tart", "stop"], ["tart", "delete"]]
