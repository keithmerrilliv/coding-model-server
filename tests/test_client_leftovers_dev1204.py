"""DEV-1204: refused-key abort, /permissions by name, dead migration removal."""
import importlib

import pytest

from coding_model_client import commands, completion, orchestrator
from coding_model_client import history as history_mod
from coding_model_client.commands import handle_user_command
from coding_model_client.completion import KEY_REFUSED
from coding_model_client.config import config as cfg
from coding_model_client.orchestrator import _run_one_turn, TurnOutcome

THEME = {'color': '', 'icon': '', 'desc': ''}


class _FakeResponse:
    def __init__(self, status_code, text=""):
        self.status_code = status_code
        self.text = text


class _FakeSession:
    def __init__(self, status_code, text=""):
        self.status_code = status_code
        self.text = text
        self.call_count = 0

    def post(self, *args, **kwargs):
        self.call_count += 1
        return _FakeResponse(self.status_code, self.text)


class _FakeBudget:
    def __init__(self):
        self.current = 0
        self.max_iterations = 10

    def increment(self):
        self.current += 1


class _FakePlan:
    is_empty = True
    goal = None
    steps = []

    def display(self):
        return None


class _FakeConfidence:
    current_confidence = None


class _QueryType:
    value = "IMPLEMENT"


class _FakeCtx:
    def __init__(self):
        self.budget = _FakeBudget()
        self.plan = _FakePlan()
        self.confidence = _FakeConfidence()
        self.query_type = _QueryType()

    def should_force_synthesis(self):
        return False

    def process_response(self, text):
        return text

    def get_pre_completion_injection(self):
        return None


def _completion_setup(monkeypatch, status_code):
    session = _FakeSession(status_code)
    monkeypatch.setattr(completion, "_SESSION", session)
    prints = []
    monkeypatch.setattr(completion, "print_colored", lambda t, c: prints.append(t))
    return session, prints


def test_t1_http_401_returns_key_refused(monkeypatch):
    session, prints = _completion_setup(monkeypatch, 401)
    result = completion.get_completion([{"role": "user", "content": "hi"}],
                                       "implementer", THEME)
    assert result == (None, completion.KEY_REFUSED, None)
    assert session.call_count == 1
    assert any("ADMIN_API_KEY" in p and "401" in p for p in prints)


def test_t2_http_403_returns_key_refused(monkeypatch):
    session, prints = _completion_setup(monkeypatch, 403)
    result = completion.get_completion([{"role": "user", "content": "hi"}],
                                       "implementer", THEME)
    assert result == (None, completion.KEY_REFUSED, None)
    assert session.call_count == 1
    assert any("ADMIN_API_KEY" in p and "403" in p for p in prints)


def test_t3_http_500_still_generic_failure(monkeypatch):
    session, _prints = _completion_setup(monkeypatch, 500)
    result = completion.get_completion([{"role": "user", "content": "hi"}],
                                       "implementer", THEME)
    assert result == (None, None, None)
    assert session.call_count == 1


def _turn_state():
    return orchestrator.TurnState(
        history=[{"role": "user", "content": "hi"}],
        model="implementer",
        agent_theme=dict(THEME),
        agentic_ctx=_FakeCtx(),
    )


def _stub_turn(monkeypatch, completion_result, compact_calls):
    monkeypatch.setattr(orchestrator, "save_chat_history", lambda *a, **kw: None)
    monkeypatch.setattr(orchestrator, "print_colored", lambda t, c: None)
    monkeypatch.setattr(orchestrator, "_check_history_budget", lambda *a, **kw: None)
    monkeypatch.setattr(orchestrator, "compact_conversation",
                        lambda *a, **kw: compact_calls.append(1))
    monkeypatch.setattr(orchestrator, "get_completion",
                        lambda *a, **kw: completion_result)


def test_t4_refused_key_aborts_without_compacting(monkeypatch):
    compact_calls = []
    _stub_turn(monkeypatch, (None, KEY_REFUSED, None), compact_calls)
    state = _turn_state()
    outcome = _run_one_turn(state)
    assert outcome is TurnOutcome.ABORTED
    assert len(compact_calls) == 0
    assert state.consecutive_errors == 0


def test_t5_generic_failure_still_continues(monkeypatch):
    compact_calls = []
    _stub_turn(monkeypatch, (None, None, None), compact_calls)
    state = _turn_state()
    outcome = _run_one_turn(state)
    assert outcome is TurnOutcome.CONTINUE
    assert len(compact_calls) == 1


class _PermRecorder:
    def __init__(self):
        self.calls = []

    def set_permission_mode(self, name):
        self.calls.append(name)


def _perm_setup(monkeypatch, mode="default"):
    recorder = _PermRecorder()
    prints = []
    monkeypatch.setattr(commands, "_tool_handlers", recorder)
    monkeypatch.setattr(commands, "print_colored", lambda t, c: prints.append(t))
    monkeypatch.setattr(cfg, "PERMISSION_MODE", mode)
    return recorder, prints


@pytest.mark.parametrize("cmd,expected", [
    ("/permissions acceptEdits", "acceptEdits"),
    ("/permissions ACCEPTEDITS", "acceptEdits"),
    ("/permissions yolo", "yolo"),
])
def test_t6_permissions_accepts_mode_name(monkeypatch, cmd, expected):
    recorder, _prints = _perm_setup(monkeypatch)
    result = handle_user_command(cmd, [], "implementer", dict(THEME))
    assert cfg.PERMISSION_MODE == expected
    assert expected in recorder.calls
    assert result == (True, "implementer")


def test_t7_unknown_mode_leaves_mode_unchanged(monkeypatch):
    recorder, prints = _perm_setup(monkeypatch, mode="default")
    result = handle_user_command("/permissions nonsense", [], "implementer", dict(THEME))
    assert cfg.PERMISSION_MODE == "default"
    assert recorder.calls == []
    assert any(p.startswith("Usage: /permissions") for p in prints)
    assert result == (True, "implementer")


def test_t8_bare_permissions_still_cycles(monkeypatch):
    _recorder, _prints = _perm_setup(monkeypatch, mode="default")
    seq = []
    for _ in range(3):
        handle_user_command("/permissions", [], "implementer", dict(THEME))
        seq.append(cfg.PERMISSION_MODE)
    assert seq == ["acceptEdits", "yolo", "default"]


def test_t9_migration_is_gone_and_main_imports():
    assert hasattr(history_mod, "migrate_legacy_sessions") is False
    importlib.import_module("coding_model_client.main")
    assert hasattr(importlib.import_module("coding_model_client.main"), "chat")
