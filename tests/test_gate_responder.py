"""Who answered each gate (DEV-977 item 1).

Every decision records a responder kind and name on the gate and in the
GATE_RESPONDED event. Callers of the API state theirs; the daemon's own
bookkeeping answers are `pipeline`; Jira reverse-sync answers are `unknown`
with the issue key; gates decided before the columns existed are backfilled
once, `script` for the test-drive script's fixed note and `unknown` otherwise.
"""
import sqlite3
from types import SimpleNamespace
from unittest import mock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

import coding_model_server.routes.autonomous as routes
from coding_model_autonomous.db import Database
from coding_model_autonomous.jira_sync import JiraSync
from coding_model_autonomous.models import (
    EventKind,
    GateRespondRequest,
    GateType,
    SpecStatus,
)


@pytest.fixture
def gate(db):
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    db.update_spec_status(spec.id, SpecStatus.EXECUTING)
    return db.create_gate(spec_id=spec.id, gate_type=GateType.CODE_REVIEW,
                          prompt_md="## review me")


def _responded(db, spec_id):
    return [e for e in db.list_recent_events(spec_id=spec_id, limit=100)
            if e.kind is EventKind.GATE_RESPONDED]


def test_the_gate_and_its_event_record_the_responder(db, gate):
    db.respond_to_gate(gate.id, "approved", notes="ok",
                       responded_by=("session", "claude-code zooshly"))
    g = db.get_gate(gate.id)
    assert (g.responded_by_kind, g.responded_by_name) == ("session", "claude-code zooshly")
    [ev] = _responded(db, gate.spec_id)
    assert ev.payload["responded_by"] == {"kind": "session", "name": "claude-code zooshly"}


@pytest.mark.parametrize("by", [("robot", "x"), ("human", ""), ("", "x")])
def test_an_unknown_kind_or_empty_name_is_refused(db, gate, by):
    with pytest.raises(ValueError):
        db.respond_to_gate(gate.id, "approved", responded_by=by)
    assert db.get_gate(gate.id).reviewer_decision is None


def test_the_api_requires_a_responder():
    with pytest.raises(ValidationError):
        GateRespondRequest(decision="approved")


@pytest.mark.parametrize("kind", ["pipeline", "unknown"])
def test_the_api_refuses_the_server_only_kinds(db, gate, kind):
    req = GateRespondRequest(decision="approved",
                             responded_by={"kind": kind, "name": "me"})
    with mock.patch.object(routes, "get_autonomous_db", return_value=db):
        with pytest.raises(HTTPException) as exc:
            routes.respond_to_gate(gate.id, req)
    assert exc.value.status_code == 400
    assert db.get_gate(gate.id).reviewer_decision is None


def test_the_api_records_a_script_answer(db, gate):
    req = GateRespondRequest(decision="approved",
                             responded_by={"kind": "script", "name": "auto_approve_gates.py"})
    with mock.patch.object(routes, "get_autonomous_db", return_value=db):
        out = routes.respond_to_gate(gate.id, req)
    assert (out["responded_by_kind"], out["responded_by_name"]) == ("script", "auto_approve_gates.py")


def test_a_jira_reverse_sync_answer_is_unknown_with_the_issue_key(db, gate):
    sync = JiraSync.__new__(JiraSync)
    sync.db = db
    sync._respond_from_jira(gate.id, "approved",
                            SimpleNamespace(key="AUTO-7", comments=["ship it"]))
    g = db.get_gate(gate.id)
    assert (g.responded_by_kind, g.responded_by_name) == ("unknown", "jira:AUTO-7")


def test_old_gates_are_backfilled_once_and_never_guessed(tmp_path):
    path = tmp_path / "tasks.sqlite"
    db = Database(path)
    spec = db.create_spec(title="old", source_md_path="spec.md")
    ids = [db.create_gate(spec_id=spec.id, gate_type=GateType.CODE_REVIEW,
                          prompt_md="p").id for _ in range(3)]
    db.close_all()
    # Rebuild the table as it stood before DEV-977: no responder columns,
    # one script answer, one human-looking answer, one still pending.
    c = sqlite3.connect(path)
    c.executescript("""
        ALTER TABLE review_gates DROP COLUMN responded_by_kind;
        ALTER TABLE review_gates DROP COLUMN responded_by_name;
    """)
    c.execute("UPDATE review_gates SET status='approved', reviewer_decision='approved', "
              "reviewer_notes='auto-approved by test runner' WHERE id=?", (ids[0],))
    c.execute("UPDATE review_gates SET status='approved', reviewer_decision='approved', "
              "reviewer_notes='LGTM' WHERE id=?", (ids[1],))
    c.commit()
    c.close()

    db2 = Database(path)
    got = {g.id: (g.responded_by_kind, g.responded_by_name)
           for g in (db2.get_gate(i) for i in ids)}
    assert got[ids[0]] == ("script", "auto_approve_gates.py (backfill)")
    assert got[ids[1]] == ("unknown", "backfill")
    assert got[ids[2]] == (None, None)  # pending: nobody has answered it
