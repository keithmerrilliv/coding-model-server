"""A red Xcode run ends with the reason of each failure, and the model reads it (DEV-1239)."""
import subprocess

import pytest

from coding_model_autonomous import diagnostics
from coding_model_server.daemon.reviewer_stage import _extract_actionable_test_output as shown_to_the_model
from mac_runner import failures, server, vm
from mac_runner.config import Config
from test_mac_runner_failures import ROOT, case, message, report


# ── the runner ──────────────────────────────────────────────────────────────


def _in_vm(monkeypatch, tmp_path, exit_code, command, answer=None):
    """run_tests_in_vm with tart played by a function; what it was told to run."""
    ran = []
    monkeypatch.setattr(Config, "VM_PACKAGE_CACHE", "")
    monkeypatch.setattr(vm, "sweep_leaked_vms", lambda warnings=None: [])
    monkeypatch.setattr(vm, "_wait_for_guest", lambda *a: None)
    monkeypatch.setattr(vm, "_destroy", lambda *a: None)
    monkeypatch.setattr(vm.tempfile, "gettempdir", lambda: str(tmp_path))
    done = subprocess.CompletedProcess
    monkeypatch.setattr(vm, "_push_to_guest", lambda *a, **k: done([], 0, "", ""))
    monkeypatch.setattr(vm.subprocess, "Popen", lambda *a, **k: None)

    def run(argv, **kwargs):
        ran.append(argv[-1])
        if "xcresulttool" in argv[-1]:
            return answer or done(argv, 0, report(case("A/one()", message())), "")
        return done(argv, exit_code if "xcodebuild" in argv[-1] else 0, "the log\n** TEST FAILED **", "")
    monkeypatch.setattr(vm.subprocess, "run", run)
    code, output = vm.run_tests_in_vm(tmp_path, None, command, timeout=100, resolve_timeout=10)
    return code, output, [line for line in ran if "xcresulttool" in line]


COMMAND = ["xcodebuild", "test", "-resultBundlePath", failures.BUNDLE]


def test_a_red_run_in_the_vm_ends_with_the_reasons(monkeypatch, tmp_path):
    code, output, asked = _in_vm(monkeypatch, tmp_path, 65, COMMAND)
    assert code == 65 and len(asked) == 1 and asked[0].startswith(f"cd {vm.GUEST_WORKTREE} && xcrun xcresulttool")
    assert output.index("** TEST FAILED **") < output.index("\n[failed tests] ")
    assert output.rstrip().endswith("9 flashes in a second")


@pytest.mark.parametrize("exit_code,command", [(0, COMMAND), (65, ["xcodebuild", "test"])])
def test_a_green_run_or_one_without_a_report_asks_for_nothing(monkeypatch, tmp_path, exit_code, command):
    code, output, asked = _in_vm(monkeypatch, tmp_path, exit_code, command)
    assert code == exit_code and asked == [] and "[failed tests]" not in output


def test_the_verdict_stays_when_the_report_cannot_be_read(monkeypatch, tmp_path):
    code, output, _ = _in_vm(monkeypatch, tmp_path, 65, COMMAND, subprocess.CompletedProcess([], 1, "", "broken"))
    assert code == 65 and "** TEST FAILED **" in output and "[failed tests]" not in output


@pytest.mark.parametrize("exit_code", [0, 65])
def test_a_red_run_on_the_host_ends_with_the_reasons_too(monkeypatch, tmp_path, exit_code):
    """A headset run does not go through the VM."""
    asked = []

    def run(argv, **kwargs):
        if argv == failures.READ_CMD:
            asked.append(kwargs["cwd"])
            return subprocess.CompletedProcess(
                argv, 0, report(case("A/one()", message(path=f"{tmp_path}/T.swift"))), "")
        return subprocess.CompletedProcess(argv, exit_code, "the log", "")
    monkeypatch.setattr(server.subprocess, "run", run)
    request = server.RunTestsRequest(spec_id="s1", repo="app", framework="xcodebuild_test", on_device=True)
    passed, output, code = server._run_on_host(request, tmp_path, COMMAND, None, 100, on_device=True, device="AVP")
    assert (passed, code) == (exit_code == 0, exit_code)
    assert asked == ([] if passed else [tmp_path])
    assert ("- A/one(), T.swift:19" in output) is not passed


# ── the model ───────────────────────────────────────────────────────────────

LOG = ("Compiling\n" * 900 + "Test case 'FlashTests/whole()' failed on 'My Mac - App (7)' (2.1 seconds)\n"
       "** TEST FAILED **\n")


def test_the_model_is_shown_the_reasons_whole_and_not_the_log():
    block = failures.reasons(report(case("FlashTests/whole()", message())), ROOT)
    assert shown_to_the_model(f"{LOG}\n{block}\n", "xcodebuild_test") == block


def test_without_the_reasons_the_model_is_shown_what_it_was_before():
    told = shown_to_the_model(LOG, "xcodebuild_test")
    assert "'FlashTests/whole()' failed on" in told and "TEST FAILED" in told and "Compiling" not in told


def test_a_reason_is_never_taken_for_a_build_failure():
    block = failures.reasons(report(case("A/one()", message("Caught error: .missing"))), ROOT)
    read = diagnostics.read(f"{LOG}\n{block}\n", "xcodebuild_test", passed=False)
    assert read.build_failure is None
