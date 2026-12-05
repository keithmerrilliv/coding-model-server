"""DEV-920: nothing on these paths may wait or buffer without a bound.

Found in the 2026-10-02 stability audit. Each of these could stop the pipeline
with every health check still green: a GPU read that never returns, taken
under the swap lock; a test that prints for its whole timeout, held in memory
until it exits; a COMMIT that fails and leaves the write lock taken; and a Mac
run that outlives the HTTP call that started it.
"""
import io
import sqlite3
import sys
import threading
import time
from types import SimpleNamespace
from unittest import mock

import pytest

import coding_model_server.nvml as nvml
from coding_model_autonomous import test_runner as tr
from coding_model_autonomous.db import Database
from coding_model_autonomous.models import SpecStatus


# ── a GPU read that never returns ────────────────────────────────────────────

class HangingNvml:
    """A driver wedged in the kernel: the memory read blocks until released."""

    class NVMLError(Exception):
        pass

    def __init__(self):
        self.release = threading.Event()
        self.reads = 0

    def nvmlInit(self):  # noqa: N802
        pass

    def nvmlShutdown(self):  # noqa: N802
        pass

    def nvmlDeviceGetHandleByIndex(self, index):  # noqa: N802
        return "gpu0"

    def nvmlDeviceGetMemoryInfo(self, h):  # noqa: N802
        self.reads += 1
        self.release.wait(30)
        return SimpleNamespace(free=8 * 2**30, total=16 * 2**30)


@pytest.fixture
def hung():
    f = HangingNvml()
    with mock.patch.object(nvml, "pynvml", f), \
            mock.patch.object(nvml, "_handle", None), \
            mock.patch.object(nvml, "_stuck_logged", False):
        yield f
        f.release.set()        # let the stuck reader go before the patch ends
        time.sleep(0.05)


def test_a_read_stuck_in_the_driver_returns_none_in_bounded_time(hung, caplog):
    """The swap path calls this holding the swap lock."""
    started = time.monotonic()
    assert nvml.memory_mib(timeout=0.2) is None
    assert time.monotonic() - started < 1.0
    assert "did not answer" in caplog.text


def test_later_reads_do_not_pile_up_behind_the_stuck_one(hung):
    """Each gives up on the lock; only the first thread is inside the driver."""
    for _ in range(4):
        started = time.monotonic()
        assert nvml.memory_mib(timeout=0.1) is None
        assert time.monotonic() - started < 1.0
    assert hung.reads == 1


def test_reads_resume_when_the_driver_answers_again(hung):
    assert nvml.memory_mib(timeout=0.1) is None
    hung.release.set()
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        if nvml.memory_mib(timeout=0.2) == (8192, 16384):
            return
        time.sleep(0.02)
    pytest.fail("the reader never recovered")


# ── a test that prints for its whole timeout ─────────────────────────────────

def _feed(total: int, chunk: bytes = b"x" * 65536) -> tr._BoundedCapture:
    stream = io.BufferedReader(io.BytesIO(
        b"HEAD\n" + chunk * (total // len(chunk)) + b"\nTAIL"))
    cap = tr._BoundedCapture(stream)
    assert cap.join(30)
    return cap


def test_a_flood_of_output_is_held_to_the_cap_as_it_arrives():
    """48 MiB in, and the buffers never hold more than the cap and a half."""
    cap = _feed(48 * 1024 * 1024)
    assert len(cap._head) <= tr.MAX_OUTPUT_BYTES // 2
    assert len(cap._tail) <= tr.MAX_OUTPUT_BYTES
    text = cap.text()
    assert len(text) < tr.MAX_OUTPUT_BYTES + 200
    assert text.startswith("HEAD\n") and text.endswith("\nTAIL")
    assert "... [truncated " in text


def test_the_truncation_note_counts_what_was_dropped():
    total = 6 * 1024 * 1024
    cap = _feed(total)
    sent = len(b"HEAD\n") + total + len(b"\nTAIL")
    assert f"[truncated {sent - tr.MAX_OUTPUT_BYTES} bytes of output]" in cap.text()


def test_output_under_the_cap_is_returned_whole():
    cap = _feed(65536)
    assert "truncated" not in cap.text()
    assert len(cap.text()) == len("HEAD\n") + 65536 + len("\nTAIL")


@pytest.fixture
def unsandboxed(monkeypatch):
    monkeypatch.setenv("CODING_MODEL_ALLOW_UNSANDBOXED_TESTS", "1")


def _confined(code: str, tmp_path, timeout: int = 20):
    return tr._run_confined([sys.executable, "-c", code], tmp_path, timeout,
                            what="tests")


def test_a_real_process_that_floods_stdout_is_capped(unsandboxed, tmp_path):
    ok, output = _confined(
        "import sys\n"
        "sys.stdout.write('first line\\n')\n"
        "for _ in range(160): sys.stdout.write('y' * 65536)\n"   # 10 MiB
        "sys.stdout.write('\\nlast line\\n')\n", tmp_path)
    assert ok
    assert len(output) < tr.MAX_OUTPUT_BYTES + 400
    assert output.startswith("first line") and output.endswith("last line")
    assert "... [truncated " in output


def test_exit_status_and_both_streams_still_come_back(unsandboxed, tmp_path):
    ok, output = _confined(
        "import sys; print('to out'); print('to err', file=sys.stderr); "
        "sys.exit(3)", tmp_path)
    assert ok is False
    assert "to out" in output and "to err" in output


def test_a_timeout_still_reports_what_was_printed(unsandboxed, tmp_path):
    ok, output = _confined(
        "import time; print('before the hang', flush=True); time.sleep(60)",
        tmp_path, timeout=1)
    assert ok is False
    assert "tests timed out after 1s" in output
    assert "before the hang" in output


def test_a_background_process_holding_the_pipe_is_a_timeout(unsandboxed, tmp_path):
    """communicate() waited for the pipes to close, not only for the child to
    exit (DEV-155). The same run is still a timeout, and still returns."""
    started = time.monotonic()
    ok, output = _confined(
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print('parent done', flush=True)\n", tmp_path, timeout=2)
    assert ok is False
    assert "timed out after 2s" in output and "parent done" in output
    assert time.monotonic() - started < 20


def test_a_test_process_is_the_first_the_kernel_would_kill(unsandboxed, tmp_path):
    """llama-server is the largest process on the host, so without this a
    test that eats memory gets the model server killed instead of itself."""
    ok, output = _confined(
        "import subprocess, sys\n"
        "print(open('/proc/self/oom_score_adj').read().strip())\n"
        "sys.stdout.flush()\n"
        "subprocess.run(['cat', '/proc/self/oom_score_adj'])\n", tmp_path)
    assert ok
    assert output.split() == ["1000", "1000"], "the test and what it starts"


# ── a COMMIT that fails ──────────────────────────────────────────────────────

class _FailingCommit:
    """The thread's connection, with one COMMIT that fails like a full disk."""

    def __init__(self, conn):
        self._conn = conn
        self.failed = False

    def execute(self, sql, *args):
        if sql == "COMMIT" and not self.failed:
            self.failed = True
            raise sqlite3.OperationalError("database or disk is full")
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_a_failed_commit_does_not_leave_the_write_lock_taken(tmp_path, monkeypatch):
    """Before: the transaction stayed open on this thread's connection and
    every other writer got "database is locked" until a restart."""
    db = Database(db_path=tmp_path / "t.sqlite", workspace_root=tmp_path / "ws")
    other = Database(db_path=tmp_path / "t.sqlite", workspace_root=tmp_path / "ws")
    try:
        proxy = _FailingCommit(db._conn())
        monkeypatch.setattr(db, "_conn", lambda: proxy)

        with pytest.raises(sqlite3.OperationalError, match="disk is full"):
            db.create_spec(title="lost", source_md_path="spec.md")
        assert proxy.failed

        other._conn().execute("PRAGMA busy_timeout = 200")
        spec = other.create_spec(title="next writer", source_md_path="spec.md",
                                 status=SpecStatus.PENDING_PLAN)
        assert other.get_spec(spec.id) is not None
        assert [s.title for s in other.list_specs()] == ["next writer"]
        # and the thread whose COMMIT failed can write again too
        assert db.create_spec(title="again", source_md_path="spec.md")
    finally:
        monkeypatch.undo()
        db.close_all()
        other.close_all()


# ── a Mac run that outlives the call that started it ─────────────────────────

def test_the_runner_call_outlasts_resolve_plus_the_test_timeout():
    """The runner resolves packages for up to 300s before the test's own
    timeout starts. With 30s of headroom the call gave up first, which read
    as an unreachable runner and dispatched the run a second time."""
    seen = {}

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"passed": True, "output": "Executed 2 tests"}

    def dispatch(url, payload, headers, http_timeout):
        seen["http_timeout"] = http_timeout
        return _Resp()

    with mock.patch.object(tr, "MAC_RUNNER_API_KEY", "k"), \
         mock.patch.object(tr, "MAC_RUNNER_URL", "http://runner"), \
         mock.patch.object(tr, "_log_runner_version", lambda *a, **k: None), \
         mock.patch.object(tr, "_collect_patch_files",
                           return_value=([{"path": "S.swift", "content": "x"}], None)), \
         mock.patch.object(tr, "_dispatch_with_retry", dispatch):
        tr._run_mac_runner_tests(spec_dir=mock.MagicMock(name="spec_dir"),
                                 framework="swift_test", timeout=900,
                                 repo="centipede", base_ref="main")

    assert seen["http_timeout"] >= 900 + 300 + 30
    assert seen["http_timeout"] == 900 + tr.MAC_RUNNER_HTTP_HEADROOM
