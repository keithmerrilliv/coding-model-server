"""A script signs in with a key of its own, so who answered a gate follows from
the key and not from what the caller says (DEV-1052)."""
import importlib.util
import os
import subprocess
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from coding_model_autonomous.models import GateType
from coding_model_server import runtime
from coding_model_server.config import Config
from coding_model_server.routes import autonomous
from coding_model_server.server import app

ROOT = Path(__file__).resolve().parent.parent
ADMIN, SCRIPT = {"X-Admin-Key": "admin-key"}, {"X-Admin-Key": "script-key"}


@pytest.fixture
def client(monkeypatch, db):
    monkeypatch.setattr(Config, "ADMIN_API_KEY", "admin-key")
    monkeypatch.setattr(Config, "SCRIPT_API_KEY", "script-key")
    monkeypatch.setattr(autonomous, "get_autonomous_db", lambda: db)
    return TestClient(app)              # no lifespan: nothing is started


@pytest.fixture
def gate(db):
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    return db.create_gate(spec_id=spec.id, gate_type=GateType.PLAN_APPROVAL, prompt_md="plan")


def _answer(client, gate, headers, kind):
    return client.post(f"/v1/autonomous/gates/{gate.id}/respond", headers=headers, json={
        "decision": "approved", "responded_by": {"kind": kind, "name": "x"}})


@pytest.mark.parametrize("headers,kind,status", [
    (SCRIPT, "script", 200), (SCRIPT, "human", 403), (SCRIPT, "session", 403),
    (ADMIN, "human", 200), (ADMIN, "session", 200), (ADMIN, "script", 403),
    ({}, "human", 401), ({"X-Admin-Key": "wrong"}, "script", 401),
])
def test_the_key_decides_who_may_answer(client, db, gate, headers, kind, status):
    assert _answer(client, gate, headers, kind).status_code == status
    assert db.get_gate(gate.id).responded_by_kind == (kind if status == 200 else None)


def test_the_script_key_works_as_a_bearer_token_too(client, gate):
    bearer = {"Authorization": "Bearer script-key"}
    assert _answer(client, gate, bearer, "human").status_code == 403
    assert _answer(client, gate, bearer, "script").status_code == 200


def _guarded(routes=None):
    """(method, path) of every route that asks for a key. FastAPI keeps an
    included router's routes inside a wrapper, so this looks inside those."""
    for route in app.routes if routes is None else routes:
        inner = getattr(route, "original_router", None)
        if inner is not None:
            yield from _guarded(inner.routes)
        elif isinstance(route, APIRoute) and any(
                d.call is runtime.verify_admin_key for d in route.dependant.dependencies):
            for method in route.methods - {"HEAD"}:
                yield method, route.path


@pytest.mark.parametrize("method,path", sorted(_guarded()))
def test_every_change_not_listed_is_refused_to_a_script(monkeypatch, method, path):
    """Walks the live route table, so a new route is covered the day it is added."""
    import asyncio
    from types import SimpleNamespace
    from fastapi import HTTPException
    monkeypatch.setattr(Config, "ADMIN_API_KEY", "admin-key")
    monkeypatch.setattr(Config, "SCRIPT_API_KEY", "script-key")
    request = SimpleNamespace(method=method, scope={"route": SimpleNamespace(path=path)},
                              url=SimpleNamespace(path=path), client=None)
    assert asyncio.run(runtime.verify_admin_key(request, "admin-key", None)) == runtime.PERSON
    if method == "GET" or path in runtime.SCRIPT_MAY_POST:
        assert asyncio.run(runtime.verify_admin_key(request, "script-key", None)) == runtime.SCRIPT
        return
    with pytest.raises(HTTPException) as e:
        asyncio.run(runtime.verify_admin_key(request, "script-key", None))
    assert e.value.status_code == 403


def test_what_a_script_may_post_exists_and_what_it_must_not_is_not_listed():
    posts = {p for m, p in _guarded() if m == "POST"}
    assert runtime.SCRIPT_MAY_POST <= posts
    for refused in ("cancel", "tier", "ceiling", "audit", "redeliver", "swap/reset"):
        paths = {p for p in posts if p.endswith(refused)}
        assert paths and not paths & runtime.SCRIPT_MAY_POST


def test_a_refused_change_reaches_nothing(client, db, gate):
    r = client.post(f"/v1/autonomous/specs/{gate.spec_id}/cancel", headers=SCRIPT, json={})
    assert r.status_code == 403 and "admin key" in r.text
    assert db.get_spec(gate.spec_id).status.value != "cancelled"
    assert client.get(f"/v1/autonomous/specs/{gate.spec_id}/tier", headers=SCRIPT).status_code == 200


def test_without_a_script_key_an_empty_one_does_not_sign_in(client, monkeypatch, gate):
    monkeypatch.setattr(Config, "SCRIPT_API_KEY", "")
    assert _answer(client, gate, {"X-Admin-Key": ""}, "script").status_code == 401
    assert _answer(client, gate, SCRIPT, "script").status_code == 401


@pytest.mark.parametrize("admin,script,says", [
    ("same", "same", "a key of its own"),
    ("admin", "your-secret-key-here", "a key of its own"),
    ("", "script", "without ADMIN_API_KEY"),
])
def test_the_server_refuses_to_start_on_keys_that_tell_nobody_apart(monkeypatch, admin, script, says):
    monkeypatch.setenv("CODING_MODEL_ALLOW_UNAUTH", "1")
    monkeypatch.setattr(Config, "ADMIN_API_KEY", admin)
    monkeypatch.setattr(Config, "SCRIPT_API_KEY", script)
    with pytest.raises(RuntimeError, match=says):
        runtime.enforce_admin_key_config()


def _approver(monkeypatch, **env):
    for name in ("SCRIPT_API_KEY", "ADMIN_API_KEY", "CODING_MODEL_ALLOW_UNAUTH"):
        monkeypatch.setenv(name, env.get(name, ""))    # set, so no .env file fills it in
    monkeypatch.setenv("CODING_MODEL_ALLOW_AUTO_APPROVE", "1")
    spec = importlib.util.spec_from_file_location(
        "auto_approve_gates_dev1052", ROOT / "scripts" / "auto_approve_gates.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_approver_never_falls_back_to_the_admin_key(monkeypatch, capsys):
    mod = _approver(monkeypatch, ADMIN_API_KEY="admin-key")
    monkeypatch.setattr(mod.sys, "argv", ["auto_approve_gates", "spec_x"])
    monkeypatch.setattr(mod, "_spec_status", lambda _s: pytest.fail("it went on"))
    assert mod.main() == 2 and "SCRIPT_API_KEY is not set" in capsys.readouterr().err
    assert "admin-key" not in str(mod._headers())
    assert _approver(monkeypatch, SCRIPT_API_KEY="s", ADMIN_API_KEY="a")._headers()["X-Admin-Key"] == "s"


def _add_key(path, *args):
    return subprocess.run(["bash", str(ROOT / "scripts" / "add_script_key.sh"), str(path), *args],
                          capture_output=True, text=True)


def _keys(path):
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)


def test_the_key_script_writes_once_keeps_the_file_and_prints_no_key(tmp_path):
    env = tmp_path / ".env"
    env.write_text("PORT=5000\nADMIN_API_KEY=admin\nLAST=1")       # no newline at the end
    os.chmod(env, 0o640)
    inode = env.stat().st_ino
    first = _add_key(env)
    key = _keys(env)["SCRIPT_API_KEY"]
    assert first.returncode == 0 and len(key) >= 40 and key not in first.stdout + first.stderr
    assert {k: v for k, v in _keys(env).items() if k != "SCRIPT_API_KEY"} == {
        "PORT": "5000", "ADMIN_API_KEY": "admin", "LAST": "1"}
    assert (env.stat().st_ino, env.stat().st_mode & 0o777) == (inode, 0o640)
    assert "nothing changed" in _add_key(env).stdout and _keys(env)["SCRIPT_API_KEY"] == key
    assert _add_key(env, "--rotate").returncode == 0
    assert _keys(env)["SCRIPT_API_KEY"] != key and env.read_text().count("SCRIPT_API_KEY=") == 1


def test_the_key_script_refuses_a_file_without_the_admin_key(tmp_path):
    env = tmp_path / ".env"
    env.write_text("ADMIN_API_KEY=\n")
    assert _add_key(env).returncode == 1 and env.read_text() == "ADMIN_API_KEY=\n"
