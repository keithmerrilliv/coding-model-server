import logging
import subprocess
import types

import pytest
import requests

from coding_model_autonomous import Database, delivery, target_preflight, test_runner
from coding_model_autonomous.models import GateType
from coding_model_server.daemon import policy_gate, planning

PLAN_TEXT = """\
title: Preflight plan
test_strategy:
  repo: coding-model-server
  base_ref: main
  framework: pytest
  required: true
  protected_paths: []
acceptance_criteria:
  - The plan gate opens and the suite passes.
phases:
  - name: implement
    role: implementer
    description: Implement the change.
    inputs: []
    outputs:
      - src/example.py
  - name: test
    role: tester
    description: Test the change.
    inputs:
      - src/example.py
    outputs:
      - tests/test_example.py
"""


def _recording_git(calls):
    def fake_git(cwd, *args, **kwargs):
        calls.append((cwd, args, kwargs))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    return fake_git


def _make_db_and_spec(tmp_path):
    db = Database(db_path=tmp_path / "t.sqlite", workspace_root=tmp_path / "ws")
    spec = db.create_spec(title="Preflight plan", source_md_path="spec.md")
    spec_dir = db.spec_dir(spec.id)
    spec_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "spec.md").write_text("")
    return db, spec


# T1
def test_target_of():
    assert target_preflight.target_of(
        "test_strategy:\n  repo: llab\n  base_ref: main\n  framework: swift_test"
    ) == ("llab", "main", "swift_test")
    assert target_preflight.target_of(
        "test_strategy:\n  repo: llab\n  framework: pytest") == ("llab", "HEAD", "pytest")
    assert target_preflight.target_of("[1,2]") is None
    assert target_preflight.target_of("a: b\nc: [d") is None
    assert target_preflight.target_of("{}") is None
    assert target_preflight.target_of("test_strategy:\n  base_ref: main\n") is None


# T2
def test_runner_caveat_unknown(monkeypatch):
    monkeypatch.setattr(test_runner, "_is_self_target_repo", lambda r: False)
    monkeypatch.setattr(test_runner, "tested_repository", lambda r, f: None)
    monkeypatch.setattr(test_runner, "runner_repos", lambda: ["centipede"])
    result = target_preflight.runner_caveat("llab", "swift_test")
    assert "llab" in result and "repos.yml" in result


def test_runner_caveat_known_and_none(monkeypatch):
    monkeypatch.setattr(test_runner, "_is_self_target_repo", lambda r: False)
    monkeypatch.setattr(test_runner, "tested_repository", lambda r, f: None)
    monkeypatch.setattr(test_runner, "runner_repos", lambda: ["llab"])
    assert target_preflight.runner_caveat("llab", "swift_test") == ""
    monkeypatch.setattr(test_runner, "runner_repos", lambda: None)
    assert target_preflight.runner_caveat("llab", "swift_test") == ""


def test_runner_caveat_self_target_not_asked(monkeypatch):
    called = []
    monkeypatch.setattr(test_runner, "_is_self_target_repo", lambda r: True)
    monkeypatch.setattr(test_runner, "runner_repos",
                        lambda: (called.append(1), ["x"])[1])
    assert target_preflight.runner_caveat("coding-model-server", "pytest") == ""
    assert not called


# T3
def test_delivery_no_remote(monkeypatch):
    git_calls = []
    monkeypatch.setattr(delivery, "delivery_remotes", lambda: {})
    monkeypatch.setattr(delivery, "_git", _recording_git(git_calls))
    result = target_preflight.delivery_caveats("myrepo", "main")
    assert len(result) == 1 and "AUTONOMOUS_DELIVERY_REMOTES" in result[0]
    assert not git_calls


# T4
def test_delivery_bad_credentials(monkeypatch):
    git_calls = []
    monkeypatch.setattr(delivery, "delivery_remotes", lambda: {"r": "/tmp/r.git"})
    monkeypatch.setattr(delivery, "_delivery_key", lambda repo: "/tmp/key")
    monkeypatch.setattr(delivery, "_check_delivery_credentials",
                        lambda k: "key /home/u/.ssh/id_ed25519 is not readable")
    monkeypatch.setattr(delivery, "_git", _recording_git(git_calls))
    result = target_preflight.delivery_caveats("r", "main")
    assert len(result) == 1 and "is not readable" in result[0]
    assert not git_calls


# T5
def _ok_remote(monkeypatch, git):
    monkeypatch.setattr(delivery, "delivery_remotes", lambda: {"r": "/x"})
    monkeypatch.setattr(delivery, "_delivery_key", lambda repo: "")
    monkeypatch.setattr(delivery, "_check_delivery_credentials", lambda k: None)
    monkeypatch.setattr(delivery, "_git", git)


def test_delivery_nonzero_ls_remote(monkeypatch):
    _ok_remote(monkeypatch, lambda cwd, *a, **k: types.SimpleNamespace(
        returncode=128, stdout="", stderr="fatal: could not read from remote repository"))
    result = target_preflight.delivery_caveats("r", "main")
    assert len(result) == 1 and "could not read from remote repository" in result[0]


def test_delivery_timeout(monkeypatch):
    def _raise(*_a, **_kw):
        raise subprocess.TimeoutExpired(cmd="ls-remote", timeout=20)
    _ok_remote(monkeypatch, _raise)
    result = target_preflight.delivery_caveats("r", "main")
    assert len(result) == 1 and "TimeoutExpired" in result[0]


# T6 — git's real line: 'ref: refs/heads/main', a tab, 'HEAD'.
def _symref_git(cwd, *a, **k):
    return types.SimpleNamespace(
        returncode=0, stdout="ref: refs/heads/main\tHEAD\nabc1234\tHEAD\n", stderr="")


def test_delivery_default_branch_differs(monkeypatch):
    _ok_remote(monkeypatch, _symref_git)
    result = target_preflight.delivery_caveats("r", "DEV-1098-update")
    assert len(result) == 1 and "main" in result[0] and "DEV-1098-update" in result[0]


def test_delivery_default_branch_matches(monkeypatch):
    _ok_remote(monkeypatch, _symref_git)
    results = [target_preflight.delivery_caveats("r", b) for b in (
        "main", "origin/main", "refs/heads/main", "HEAD",
        "ed6ae83c5b51469fa87a7b405b2f1294444115ef")]
    assert all(r == [] for r in results)


# T7
def test_check_order(monkeypatch):
    monkeypatch.setattr(target_preflight, "runner_caveat", lambda r, f: "RUNNER_CAVEAT")
    monkeypatch.setattr(target_preflight, "delivery_caveats", lambda r, b: ["D1", "D2"])
    result = target_preflight.check(
        "test_strategy:\n  repo: x\n  base_ref: main\n  framework: pytest\n")
    assert result == ["RUNNER_CAVEAT", "D1", "D2"]


def test_check_exception_logs_warning(monkeypatch, caplog):
    def _boom(*_a):
        raise RuntimeError("boom")
    monkeypatch.setattr(target_preflight, "target_of", lambda t: ("x", "main", "pytest"))
    monkeypatch.setattr(target_preflight, "runner_caveat", _boom)
    with caplog.at_level(logging.WARNING):
        result = target_preflight.check("test_strategy:\n  repo: x\n")
    assert result == []
    assert any(r.levelno >= 30 and r.exc_info for r in caplog.records)


# T8
def test_block():
    assert target_preflight.block([]) == ""
    result = target_preflight.block(["alpha", "beta"])
    assert "**Check the target before approving:**" in result
    assert "- alpha" in result and "- beta" in result


# T9
def test_plan_basis():
    assert policy_gate.plan_basis() == {"kind": policy_gate.PLAN_BASIS, "caveats": []}
    assert policy_gate.plan_basis(caveats=["x", ""])["caveats"] == ["x"]


# T10 — use a whole plan that passes _accept_plan's own checks; only
# target_preflight.check is replaced.
@pytest.mark.parametrize("caveats", [["the target is wrong"], []])
def test_accept_plan_preflight(tmp_path, monkeypatch, caveats):
    monkeypatch.setattr(target_preflight, "check", lambda t: caveats)
    db, spec = _make_db_and_spec(tmp_path)
    planning._accept_plan(
        db, spec, db.spec_dir(spec.id),
        types.SimpleNamespace(yaml_text=PLAN_TEXT))
    gate = db.list_gates_for_spec(spec.id, GateType.PLAN_APPROVAL)[-1]
    if caveats:
        assert "the target is wrong" in gate.prompt_md
        assert db.gate_basis(gate.id)["caveats"] == ["the target is wrong"]
    else:
        assert "Check the target" not in gate.prompt_md
        assert db.gate_basis(gate.id)["caveats"] == []


# T11
def test_runner_repos_ok(monkeypatch):
    monkeypatch.setattr(test_runner, "MAC_RUNNER_API_KEY", "k")
    resp = types.SimpleNamespace(status_code=200, json=lambda: {"repos": ["a", "b"]})
    monkeypatch.setattr(test_runner, "_SESSION",
                        types.SimpleNamespace(get=lambda url, **kw: resp))
    assert test_runner.runner_repos() == ["a", "b"]


def test_runner_repos_without_a_key_asks_nobody(monkeypatch):
    asked = []
    monkeypatch.setattr(test_runner, "MAC_RUNNER_API_KEY", "")
    monkeypatch.setattr(test_runner, "_SESSION",
                        types.SimpleNamespace(get=lambda *a, **k: asked.append(a)))
    assert test_runner.runner_repos() is None and not asked


def test_runner_repos_failures(monkeypatch):
    monkeypatch.setattr(test_runner, "MAC_RUNNER_API_KEY", "k")
    def _conn_err(*_a, **_kw):
        raise requests.ConnectionError("down")
    def _404(url, **kw):
        return types.SimpleNamespace(status_code=404, text="",
                                     json=lambda: (_ for _ in ()).throw(ValueError()))
    def _bad_json(url, **kw):
        r = types.SimpleNamespace(status_code=200)
        r.json = lambda: (_ for _ in ()).throw(ValueError())
        return r
    def _not_list(url, **kw):
        return types.SimpleNamespace(status_code=200, json=lambda: {"repos": "x"})
    results = []
    for fake in (_conn_err, _404, _bad_json, _not_list):
        monkeypatch.setattr(test_runner, "_SESSION",
                            types.SimpleNamespace(get=fake))
        results.append(test_runner.runner_repos())
    assert all(r is None for r in results)
