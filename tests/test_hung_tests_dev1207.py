"""A test that never ends is the attempt's fault, and the retry is told where it hangs (DEV-1207).

The sample below is from spec_ffe89fdd's attempt, run in the Mac's test VM on
2026-12-31: a loop that takes a semaphore and gives it straight back.
"""
import subprocess
import threading
import types

import pytest

from coding_model_autonomous import diagnostics, outcome
from mac_runner import vm

SAMPLE = """Call graph:
    2131 Thread_10073   DispatchQueue_1: com.apple.main-thread  (serial)
    + 2131 completeTaskWithClosure(swift::AsyncContext*, swift::SwiftError*)  (in libswift_Concurrency.dylib) + 1  [0x1a3dbcd41]
    +   2131 @objc closure #1 in HalluRendererTripleBufferTests.test_drawInWiring()  (in ElectricSheepTests) + 1  [0x107af5fe5]  /<compiler-generated>:0
    +     711 HalluRendererTripleBufferTests.test_drawInWiring()  (in ElectricSheepTests) + 1268  [0x107af5900]  HalluRendererTripleBufferTests.swift:205
    +     ! 678 static DispatchTime.now()  (in libswiftDispatch.dylib) + 32  [0x1a64536cc]
    +     324 HalluRendererTripleBufferTests.test_drawInWiring()  (in ElectricSheepTests) + 1276  [0x107af5908]  HalluRendererTripleBufferTests.swift:205
    +     292 HalluRendererTripleBufferTests.test_drawInWiring()  (in ElectricSheepTests) + 1420  [0x107af5998]  HalluRendererTripleBufferTests.swift:206
    +     12 HalluRenderer.beginFrame()  (in ElectricSheep) + 20  [0x104ea5998]  HalluRenderer.swift:141

Binary Images:
       0x104e90000 -        0x105007fff +com.example.ElectricSheep (1.0 - 1) <A> /Users/*/ElectricSheep.app/Contents/MacOS/ElectricSheep
       0x107aa8000 -        0x107b07fff +com.example.ElectricSheepTests (1.0 - 1) <B> /Users/*/ElectricSheep.app/Contents/PlugIns/ElectricSheepTests.xctest/Contents/MacOS/ElectricSheepTests
"""
STUCK = ["HalluRendererTripleBufferTests.test_drawInWiring() at HalluRendererTripleBufferTests.swift:205",
         "HalluRendererTripleBufferTests.test_drawInWiring() at HalluRendererTripleBufferTests.swift:206"]
PHASES = "[vm] phases: boot 26.8s, sync 0.0s, cache push 1.3s, resolve 13.9s\n"


def judge(output):
    return outcome.classify_test_run(output, role="implementer", passed=False,
                                     build_reason=None, unreachable=False)


def test_only_lines_of_the_test_bundle_are_named():
    assert vm._stuck_in(SAMPLE) == STUCK
    assert vm._stuck_in("sample: no such process\n") == []


def timed_out_run(monkeypatch, tmp_path, sample):
    """run_tests_in_vm with a test step that hits its limit after the app was looked at."""
    looked = threading.Event()

    def run(cmd, **kw):
        if cmd[-1] == vm._HANG_PROBE_SCRIPT:
            looked.set()
            return subprocess.CompletedProcess(cmd, 0, stdout=sample, stderr="")
        if "xcodebuild test" in cmd[-1]:
            assert looked.wait(10), "nothing looked at the app before the limit"
            raise subprocess.TimeoutExpired(cmd, 5, output=b"Touch ElectricSheepTests.xctest")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    boot = types.SimpleNamespace(poll=lambda: None, kill=lambda: None, returncode=None)
    monkeypatch.setattr(vm, "subprocess", types.SimpleNamespace(
        run=run, Popen=lambda *a, **kw: boot, TimeoutExpired=subprocess.TimeoutExpired,
        DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT))
    code, output = vm.run_tests_in_vm(tmp_path, None, ["xcodebuild", "test"],
                                      timeout=5, resolve_timeout=5)
    assert code is None and "Tests timed out after 5s" in output
    return output


def test_what_the_runner_writes_is_what_the_pipeline_reads(monkeypatch, tmp_path):
    output = timed_out_run(monkeypatch, tmp_path, SAMPLE)
    assert diagnostics.detect_hung_test(output) == STUCK
    failure = judge(output)
    assert failure.cls is outcome.FailureClass.TESTS_FAILED
    assert STUCK[0] in failure.detail


def test_a_timeout_nobody_can_explain_is_still_no_verdict(monkeypatch, tmp_path):
    output = timed_out_run(monkeypatch, tmp_path, "")
    assert diagnostics.detect_hung_test(output) == []
    assert judge(output).cls is outcome.FailureClass.SANDBOX_PROVISIONING


@pytest.mark.parametrize("output", [
    PHASES + "[resolve step exceeded its 300s budget — no test was run]\n",
    PHASES + "Tests timed out after 1200s\n",
    "[vm] guest not reachable through tart exec within 300s\n",
])
def test_a_machine_fault_is_still_no_verdict(output):
    assert judge(output).cls is outcome.FailureClass.SANDBOX_PROVISIONING
