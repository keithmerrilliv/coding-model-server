"""A park that comes back after approval is left with a person (DEV-1131).

2026-12-21, spec_fb0facb8: the sandbox could not import the repository's own
package. The implementer parked after six tries, auto_approve_gates.py
approved the park within 15 s, the count restarted, and the twelve-minute
cycle ran until the approver was stopped by hand.

Two changes:
* the auto-approver approves a task's park once; the same task parking
  again is left open for a person, and the script exits with code 3;
* a missing repository package parks after one retry (cap 1), because the
  next attempt runs in a sandbox built the same way.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from coding_model_autonomous import GateType, SpecStatus, TaskStatus
from coding_model_autonomous.models import EventKind
from coding_model_autonomous.outcome import (
    NO_VERDICT_CAP, Failure, FailureClass, Hooks, classify_test_run, dispose,
)

MISSING = "E   ModuleNotFoundError: No module named 'coding_model_autonomous'"
SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "auto_approve_gates.py"


# ── outcome: the missing-package cap ─────────────────────────────────────

def missing_package():
    return classify_test_run(MISSING, role="implementer", passed=False,
                             build_reason=MISSING, unreachable=False,
                             packages={"coding_model_autonomous"})


@pytest.fixture
def db(tmp_path):
    from coding_model_autonomous.db import Database
    database = Database(db_path=tmp_path / "park.sqlite",
                        workspace_root=tmp_path / "ws")
    yield database
    database.close_all()


@pytest.fixture
def spec_impl(db):
    spec = db.create_spec(title="t", source_md_path="spec.md",
                          status=SpecStatus.EXECUTING)
    impl = db.create_task(spec_id=spec.id, agent="implementer",
                          role="implementer", title="implement")
    return spec, db.get_task(impl.id)


def hooks():
    return Hooks(max_retries=lambda: 5, synthesize=None,
                 reviewer_parse_retries=lambda: 1)


def classified(db, spec_id):
    return [json.loads(e.payload_json or "{}") for e in
            db.list_events_by_kind(spec_id=spec_id,
                                   kind=EventKind.FAILURE_CLASSIFIED,
                                   limit=200)]


def test_a_missing_repository_package_is_capped_at_one():
    f = missing_package()
    assert f.cls is FailureClass.SANDBOX_PROVISIONING
    assert f.cap == 1


def test_other_sandbox_faults_keep_the_default_cap():
    vm = Failure(FailureClass.SANDBOX_PROVISIONING, "implementer", "sandbox",
                 "the test VM never ran the code: boot timeout",
                 phase="build_check", extra={"vm_infrastructure": True})
    assert vm.cap == NO_VERDICT_CAP
    repo = Failure(FailureClass.SANDBOX_PROVISIONING, "implementer", "sandbox",
                   "the runner could not prepare the repository: clone failed",
                   phase="build_check", extra={"runner_repo": True})
    assert repo.cap == NO_VERDICT_CAP


def test_one_retry_then_park(db, spec_impl):
    spec, impl = spec_impl
    first = dispose(db, spec, db.get_task(impl.id), missing_package(), hooks())
    assert first.action == "requeue"
    second = dispose(db, spec, db.get_task(impl.id), missing_package(), hooks())
    assert second.action == "park" and second.consecutive == 2
    (gate,) = db.list_gates_for_spec(spec.id, GateType.CLARIFICATION)
    assert gate.prompt_md.startswith("## Infrastructure gate")
    assert [e["disposition"] for e in classified(db, spec.id)] == ["park", "requeue"]


def test_an_approved_park_gets_its_one_retry_again(db, spec_impl):
    spec, impl = spec_impl
    for _ in range(2):
        dispose(db, spec, db.get_task(impl.id), missing_package(), hooks())
    (gate,) = db.list_gates_for_spec(spec.id, GateType.CLARIFICATION)
    db.respond_to_gate(gate.id, "approved", notes="fixed the sandbox",
                       responded_by=("human", "operator"))
    db.update_task_status(impl.id, TaskStatus.PENDING)
    assert dispose(db, spec, db.get_task(impl.id), missing_package(),
                   hooks()).action == "requeue"


# ── auto_approve_gates.py: a park is approved once per task ──────────────

@pytest.fixture
def approver(monkeypatch):
    monkeypatch.setenv("CODING_MODEL_ALLOW_AUTO_APPROVE", "1")
    monkeypatch.setenv("SCRIPT_API_KEY", "a-script-key")
    spec = importlib.util.spec_from_file_location("auto_approve_gates_dev1131", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(mod, "_policy_note", lambda _g: "policy n/a")
    return mod


def gate(gid, task="task_1", heading="## Infrastructure gate: x", kind="clarification"):
    return {"id": gid, "gate_type": kind, "task_id": task, "prompt_md": heading}


def drive(mod, monkeypatch, rounds, status="executing"):
    """Run main() over *rounds*, one list of open gates per poll; the spec
    turns done once the rounds run out."""
    polls = iter(rounds)
    approved: list[str] = []
    state = {"status": status}

    def open_gates(_spec):
        try:
            return next(polls)
        except StopIteration:
            state["status"] = "done"
            return []

    monkeypatch.setattr(mod, "_spec_status", lambda _s: state["status"])
    monkeypatch.setattr(mod, "_open_gates", open_gates)
    monkeypatch.setattr(mod, "_approve", lambda gid, notes="": approved.append(gid))
    monkeypatch.setattr(mod.sys, "argv", ["auto_approve_gates", "spec_x",
                                          "--interval", "0"])
    return mod.main(), approved


def test_park_key(approver):
    assert approver.park_key(gate("g")) == "task_1"
    assert approver.park_key(gate("g", heading="## Configuration gate: y")) == "task_1"
    assert approver.park_key(gate("g", task=None)) == "planner"
    assert approver.park_key(gate("g", heading="## Questions for you")) is None
    assert approver.park_key(gate("g", kind="code_review")) is None


def test_a_second_park_of_the_same_task_is_left_open(approver, monkeypatch, capsys):
    code, approved = drive(approver, monkeypatch,
                           [[gate("g1")], [], [gate("g2")]])
    assert code == approver.EXIT_REPEAT_PARK == 3
    assert approved == ["g1"]
    assert "LEFT gate g2" in capsys.readouterr().out


def test_parks_of_different_tasks_are_each_approved_once(approver, monkeypatch):
    code, approved = drive(approver, monkeypatch,
                           [[gate("g1", task="a")], [gate("g2", task="b")]])
    assert code == 0
    assert approved == ["g1", "g2"]


def test_other_gates_are_approved_as_before(approver, monkeypatch):
    rounds = [[gate("p1", kind="plan_approval", heading="plan")],
              [gate("q1", heading="## Questions")],
              [gate("q2", heading="## Questions")],
              [gate("c1", kind="code_review", heading="review")]]
    code, approved = drive(approver, monkeypatch, rounds)
    assert code == 0
    assert approved == ["p1", "q1", "q2", "c1"]


def test_a_failed_approval_does_not_count_as_approved(approver, monkeypatch):
    calls = {"n": 0}
    import requests

    def flaky(gid, notes=""):
        calls["n"] += 1
        if calls["n"] == 1:
            raise requests.ConnectionError("down")
        approved.append(gid)

    approved: list[str] = []
    polls = iter([[gate("g1")], [gate("g1")]])
    state = {"status": "executing"}

    def open_gates(_s):
        try:
            return next(polls)
        except StopIteration:
            state["status"] = "done"
            return []

    monkeypatch.setattr(approver, "_spec_status", lambda _s: state["status"])
    monkeypatch.setattr(approver, "_open_gates", open_gates)
    monkeypatch.setattr(approver, "_approve", flaky)
    monkeypatch.setattr(approver.sys, "argv", ["x", "spec_x", "--interval", "0"])
    assert approver.main() == 0
    assert approved == ["g1"]
