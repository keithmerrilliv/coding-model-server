"""DEV-998 (part 2): the mac runner reports its capabilities and its busyness.

Nothing in this file needs a Mac: the toolchain probe is faked at
`subprocess.run`, and the only real thing exercised is the FastAPI wiring.
"""
from __future__ import annotations

import subprocess
import threading

import pytest

from mac_runner import capabilities, server

# ── the counter ──────────────────────────────────────────────────────────────

def test_t1_counter_tracks_nesting():
    counter = capabilities.RunCounter()
    assert counter.count == 0
    with counter.running():
        assert counter.count == 1
        with counter.running():
            assert counter.count == 2
        assert counter.count == 1
    assert counter.count == 0


def test_t2_a_raising_body_still_decrements_and_propagates():
    counter = capabilities.RunCounter()
    with pytest.raises(RuntimeError):
        with counter.running():
            raise RuntimeError("boom")
    assert counter.count == 0


def test_t3_concurrent_entrances_leave_nothing_behind():
    counter = capabilities.RunCounter()

    def worker() -> None:
        for _ in range(200):
            with counter.running():
                pass

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert counter.count == 0


# ── the toolchain probe ──────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _forget_xcode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test starts as if this process had never asked."""
    monkeypatch.setattr(capabilities, "_XC_VERSION", None)


def _fake_run(monkeypatch: pytest.MonkeyPatch, calls: list,
              result: object) -> None:
    def _run(*args: object, **kwargs: object) -> object:
        calls.append(args)
        if isinstance(result, BaseException):
            raise result
        return result
    monkeypatch.setattr(capabilities.subprocess, "run", _run)


def test_t4_version_is_parsed_once_and_then_remembered(monkeypatch: pytest.MonkeyPatch):
    calls: list = []
    _fake_run(monkeypatch, calls, subprocess.CompletedProcess(
        args=["xcodebuild"], returncode=0,
        stdout="Xcode 27.3\nBuild version 27C47\n", stderr=""))
    assert capabilities.xcode_version() == "27.3"
    assert capabilities.xcode_version() == "27.3"
    assert len(calls) == 1


def test_t5a_missing_toolchain(monkeypatch: pytest.MonkeyPatch):
    calls: list = []
    _fake_run(monkeypatch, calls, FileNotFoundError("xcodebuild not found"))
    assert capabilities.xcode_version() == ""
    assert capabilities.xcode_version() == ""
    assert len(calls) == 2


def test_t5b_timeout(monkeypatch: pytest.MonkeyPatch):
    calls: list = []
    _fake_run(monkeypatch, calls, subprocess.TimeoutExpired(
        cmd="xcodebuild -version", timeout=20))
    assert capabilities.xcode_version() == ""
    assert capabilities.xcode_version() == ""
    assert len(calls) == 2


def test_t5c_nonzero_exit(monkeypatch: pytest.MonkeyPatch):
    calls: list = []
    _fake_run(monkeypatch, calls, subprocess.CompletedProcess(
        args=["xcodebuild"], returncode=1, stdout="", stderr="error"))
    assert capabilities.xcode_version() == ""
    assert capabilities.xcode_version() == ""
    assert len(calls) == 2


def test_t5d_unrecognisable_output(monkeypatch: pytest.MonkeyPatch):
    calls: list = []
    _fake_run(monkeypatch, calls, subprocess.CompletedProcess(
        args=["xcodebuild"], returncode=0,
        stdout="garbage\nsecond line\n", stderr=""))
    assert capabilities.xcode_version() == ""
    assert capabilities.xcode_version() == ""
    assert len(calls) == 2


# ── the capability dictionary ────────────────────────────────────────────────

def test_t6_describe_sorts_and_reads_the_live_count():
    with capabilities.RUNS.running():
        result = capabilities.describe(
            ["b", "a"], ["xcodebuild_test", "swift_test"], True)
    assert set(result.keys()) == {"repos", "frameworks", "device_tests",
                                  "busy", "xcode"}
    assert result["repos"] == ["a", "b"]
    assert result["frameworks"] == ["swift_test", "xcodebuild_test"]
    assert result["device_tests"] is True
    assert result["busy"] == 1


# ── the endpoints ────────────────────────────────────────────────────────────

def test_t7_version_carries_the_old_and_the_new_keys(runner_client):
    client = runner_client()
    resp = client.get("/v1/version", headers={"X-Runner-Key": "test-key"})
    assert resp.status_code == 200
    body = resp.json()
    for key in ("commit", "dirty", "timeouts", "git_lfs",
                "repos", "frameworks", "device_tests", "busy", "xcode"):
        assert key in body


def test_t7_version_still_needs_the_key(runner_client):
    assert runner_client().get("/v1/version").status_code == 401


def test_t8_health_leaks_none_of_it(runner_client):
    body = runner_client().get("/health").json()
    for key in ("repos", "frameworks", "device_tests", "busy", "xcode"):
        assert key not in body


def test_t9_a_dispatch_is_counted_only_while_it_runs(
        monkeypatch: pytest.MonkeyPatch, runner_client):
    recorded: list[int] = []

    def fake_run_tests(req) -> server.RunTestsResponse:
        recorded.append(capabilities.RUNS.count)
        return server.RunTestsResponse(passed=True, output="ok", duration_sec=0.0)

    monkeypatch.setattr(server, "_run_tests", fake_run_tests)
    client = runner_client()
    resp = client.post(
        "/v1/run_tests",
        json={"spec_id": "s", "repo": "r", "framework": "swift_test"},
        headers={"X-Runner-Key": "test-key"})
    assert resp.status_code == 200
    assert recorded == [1]
    assert capabilities.RUNS.count == 0
