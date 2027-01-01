"""A test run on this host outside a checkout: a spec without a repository here,
and how settings reach the sandboxed process."""
import subprocess
from unittest import mock

import pytest

from coding_model_autonomous import test_runner as tr


@pytest.fixture
def spec_dir(tmp_path):
    d = tmp_path / "spec_test"
    d.mkdir()
    return d


def _capture_confined(captured):
    def fake(raw_cmd, spec_dir, timeout, **kwargs):
        captured.update(cmd=raw_cmd, dir=spec_dir, kwargs=kwargs)
        return True, "ok"
    return fake


@pytest.mark.parametrize("repo", [None, "elsewhere"])
def test_without_a_repository_here_the_specs_folder_is_what_is_tested(spec_dir, repo):
    captured = {}
    with mock.patch.object(tr, "_run_confined", _capture_confined(captured)):
        tr._run_local_tests(spec_dir, "pytest", 60, repo=repo)
    assert captured["dir"] == spec_dir and captured["cmd"][-1] == str(spec_dir)
    assert captured["kwargs"] == {"what": "tests"}


def test_run_tests_threads_repo_to_local_runner(spec_dir):
    with mock.patch.object(tr, "_run_local_tests",
                           return_value=(True, "ok")) as run_local:
        tr.run_tests(spec_dir, framework="pytest", timeout=5,
                     repo="coding-model-server", base_ref="main")
    assert run_local.call_args.kwargs["repo"] == "coding-model-server"


# ── extra_env delivery in both confinement modes ─────────────────────────────

class _FakeProc:
    """What _run_confined reads from a finished process: its two pipes,
    drained as they fill (DEV-920), and its exit."""
    pid = 4242
    returncode = 0

    def __init__(self):
        import io
        self.stdout = io.BufferedReader(io.BytesIO(b"ok"))
        self.stderr = io.BufferedReader(io.BytesIO(b""))

    def wait(self, timeout=None):
        return 0


def test_sandbox_mode_translates_extra_env_to_setenv(spec_dir, monkeypatch):
    monkeypatch.delenv("CODING_MODEL_ALLOW_UNSANDBOXED_TESTS", raising=False)
    monkeypatch.setattr(tr, "_sandbox_available", lambda: True)
    monkeypatch.setattr(tr.seccomp_filter, "build_seccomp_bpf_fd", lambda: None)
    seen = {}

    def fake_popen(cmd, **kwargs):
        seen["cmd"] = cmd
        return _FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    tr._run_confined(["true"], spec_dir, 5, what="tests",
                     extra_env={"PYTHONPATH": "/somewhere/src"})
    cmd = seen["cmd"]
    idx = cmd.index("/somewhere/src")
    assert cmd[idx - 2 : idx] == ["--setenv", "PYTHONPATH"]
    assert idx < cmd.index("--")  # a bwrap arg, not part of the test command


def test_unsandboxed_mode_merges_extra_env(spec_dir, monkeypatch):
    monkeypatch.setenv("CODING_MODEL_ALLOW_UNSANDBOXED_TESTS", "1")
    seen = {}

    def fake_popen(cmd, **kwargs):
        seen["env"] = kwargs.get("env")
        return _FakeProc()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    tr._run_confined(["true"], spec_dir, 5, what="tests",
                     extra_env={"PYTHONPATH": "/somewhere/src"})
    assert seen["env"]["PYTHONPATH"] == "/somewhere/src"
    assert "PATH" in seen["env"]  # merged over os.environ, not replacing it
