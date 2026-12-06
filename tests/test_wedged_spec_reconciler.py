"""DEV-919: a spec must not sit in EXECUTING with nothing that can move it.

The 2026-10-02 stability audit found four states the tick read and did nothing
about, each reachable by a crash between two commits: a FAILED current task, a
task parked on a gate that was never opened, a task list shorter than the plan,
and a plan role no agent runs. Each test builds one of them by hand and runs
one tick. The same change makes the two-commit writes one commit, so the last
tests pin that as well.
"""
import pytest
import yaml

from coding_model_server.daemon import execution
from coding_model_server.daemon import delivery_stage
from coding_model_server.daemon import planning
from coding_model_autonomous import settings
from coding_model_autonomous.models import (
    EventKind, GateStatus, GateType, SpecStatus, TaskStatus,
)

PLAN = {"phases": [
    {"name": "design", "role": "architect"},
    {"name": "implement", "role": "implementer"},
    {"name": "test", "role": "reviewer"},
]}


def _spec(db, plan=PLAN):
    s = db.create_spec(title="demo", source_md_path="spec.md",
                       status=SpecStatus.EXECUTING)
    db.update_spec_status(s.id, SpecStatus.EXECUTING,
                          normalized_yaml=yaml.safe_dump(plan))
    return db.get_spec(s.id)


def _task(db, spec, role, status=TaskStatus.PENDING):
    t = db.create_task(spec_id=spec.id, agent=role, role=role, title=role)
    if status is not TaskStatus.PENDING:
        db.update_task_status(t.id, status)
    return db.get_task(t.id)


def _anomalies(db, spec, role):
    return [e.payload for e in db.list_events_by_kind(
        spec_id=spec.id, kind=EventKind.AGENT_RAN, limit=-1)
        if (e.payload or {}).get("role") == role]


# ── a FAILED current task ────────────────────────────────────────────────────

def test_a_failed_current_task_ends_the_spec(db, caplog):
    """A termination cut off after the task write: the task is FAILED, the
    spec still EXECUTING. Nothing acted on it, with no gate and no log line."""
    spec = _spec(db)
    _task(db, spec, "architect", TaskStatus.DONE)
    failed = _task(db, spec, "implementer", TaskStatus.FAILED)
    later = _task(db, spec, "reviewer")

    execution._process_executing(db, spec)

    assert db.get_spec(spec.id).status is SpecStatus.FAILED
    assert db.get_task(failed.id).status is TaskStatus.FAILED
    assert db.get_task(later.id).status is TaskStatus.SKIPPED
    assert "interrupted termination" in caplog.text


# ── parked with no gate to answer ────────────────────────────────────────────

def test_a_task_parked_with_no_gate_runs_again(db):
    """A crash between "task → BLOCKED_ON_REVIEW" and the gate insert. "No
    gate" read as "waiting on the human", who had been asked nothing."""
    spec = _spec(db)
    task = _task(db, spec, "architect", TaskStatus.BLOCKED_ON_REVIEW)

    execution._process_executing(db, spec)

    fresh = db.get_task(task.id)
    assert fresh.status is TaskStatus.PENDING
    assert fresh.retry_count == 1
    assert db.get_spec(spec.id).status is SpecStatus.EXECUTING
    [record] = _anomalies(db, spec, "crash_recovery")
    assert "no design_approval gate" in record["why"]


def test_a_task_parked_on_only_a_cancelled_gate_runs_again(db):
    spec = _spec(db)
    task = _task(db, spec, "implementer", TaskStatus.BLOCKED_ON_REVIEW)
    gate = db.create_gate(spec_id=spec.id, task_id=task.id,
                          gate_type=GateType.CODE_REVIEW, prompt_md="review")
    db.cancel_gate(gate.id)

    execution._process_executing(db, spec)

    assert db.get_task(task.id).status is TaskStatus.PENDING
    [record] = _anomalies(db, spec, "crash_recovery")
    assert "only a cancelled code_review gate" in record["why"]


def test_a_pending_gate_is_still_waited_on(db):
    spec = _spec(db)
    task = _task(db, spec, "architect", TaskStatus.BLOCKED_ON_REVIEW)
    db.create_gate(spec_id=spec.id, task_id=task.id,
                   gate_type=GateType.DESIGN_APPROVAL, prompt_md="review")

    execution._process_executing(db, spec)

    assert db.get_task(task.id).status is TaskStatus.BLOCKED_ON_REVIEW
    assert _anomalies(db, spec, "crash_recovery") == []


def test_a_pending_clarification_counts_as_a_gate(db):
    """outcome.park leaves the task on a CLARIFICATION gate, with no gate of
    the role's own type. That is a human being waited on, not a wedge."""
    spec = _spec(db)
    task = _task(db, spec, "implementer", TaskStatus.BLOCKED_ON_REVIEW)
    db.create_gate(spec_id=spec.id, task_id=task.id,
                   gate_type=GateType.CLARIFICATION, prompt_md="infra back?")

    execution._process_executing(db, spec)

    assert db.get_task(task.id).status is TaskStatus.BLOCKED_ON_REVIEW


def test_gateless_recovery_spends_the_crash_recovery_budget(db):
    """It re-runs an agent, so it is bounded like any other recovery."""
    spec = _spec(db)
    task = _task(db, spec, "architect", TaskStatus.BLOCKED_ON_REVIEW)
    for _ in range(settings.MAX_RETRIES):
        execution._process_executing(db, db.get_spec(spec.id))
        db.update_task_status(task.id, TaskStatus.BLOCKED_ON_REVIEW)

    execution._process_executing(db, db.get_spec(spec.id))

    assert db.get_spec(spec.id).status is SpecStatus.FAILED


# ── fewer tasks than the plan has phases ─────────────────────────────────────

def test_a_short_task_list_is_completed_not_marked_done(db, monkeypatch):
    """A bootstrap cut short left only the first task; when it finished,
    "every task is done" marked the spec DONE without running the plan."""
    monkeypatch.setattr(delivery_stage, "_attempt_delivery", lambda *a, **k: pytest.fail(
        "a spec with two phases unrun must not be delivered"))
    spec = _spec(db)
    _task(db, spec, "architect", TaskStatus.DONE)

    execution._process_executing(db, spec)

    tasks = db.list_tasks_for_spec(spec.id)
    assert [t.role for t in tasks] == ["architect", "implementer", "reviewer"]
    assert [t.status for t in tasks][1:] == [TaskStatus.PENDING] * 2
    assert db.get_spec(spec.id).status is SpecStatus.EXECUTING
    [record] = _anomalies(db, spec, "reconciler")
    assert record["anomaly"] == "task_dag_completed"
    assert (record["had"], record["added"]) == (1, 2)


def test_a_complete_task_list_still_finishes(db, monkeypatch):
    delivered = []
    monkeypatch.setattr(delivery_stage, "_attempt_delivery",
                        lambda db_, s: delivered.append(s.id))
    spec = _spec(db)
    for role in ("architect", "implementer", "reviewer"):
        _task(db, spec, role, TaskStatus.DONE)

    execution._process_executing(db, spec)

    assert db.get_spec(spec.id).status is SpecStatus.DONE
    assert delivered == [spec.id]


def test_tasks_that_do_not_line_up_with_the_plan_are_left_alone(db, monkeypatch):
    """Not a prefix of the plan, so not something this can complete."""
    monkeypatch.setattr(delivery_stage, "_attempt_delivery", lambda *a, **k: None)
    spec = _spec(db)
    _task(db, spec, "reviewer", TaskStatus.DONE)

    execution._process_executing(db, spec)

    assert len(db.list_tasks_for_spec(spec.id)) == 1
    assert db.get_spec(spec.id).status is SpecStatus.DONE


# ── bootstrap ────────────────────────────────────────────────────────────────

def test_a_role_no_agent_runs_fails_the_spec_at_bootstrap(db):
    """It used to be found when the task started: the task went FAILED and
    the spec stayed EXECUTING."""
    spec = _spec(db, {"phases": [{"name": "design", "role": "architect"},
                                 {"name": "qa", "role": "tester"}]})

    execution._process_executing(db, spec)

    assert db.get_spec(spec.id).status is SpecStatus.FAILED
    assert db.list_tasks_for_spec(spec.id) == []


def test_bootstrap_creates_every_task_or_none(db, monkeypatch):
    spec = _spec(db)
    real, calls = db.create_task, []

    def second_one_fails(**kw):
        calls.append(kw["role"])
        if len(calls) == 2:
            raise RuntimeError("killed mid-bootstrap")
        return real(**kw)
    monkeypatch.setattr(db, "create_task", second_one_fails)

    with pytest.raises(RuntimeError):
        execution._process_executing(db, spec)

    assert db.list_tasks_for_spec(spec.id) == []


# ── one commit where there were two ──────────────────────────────────────────

def test_parking_a_task_and_opening_its_gate_is_one_commit(db, monkeypatch):
    spec = _spec(db)
    task = _task(db, spec, "architect", TaskStatus.RUNNING)
    monkeypatch.setattr(db, "create_gate", lambda **kw: (_ for _ in ()).throw(
        RuntimeError("killed before the gate")))

    with pytest.raises(RuntimeError):
        db.block_task_on_gate(spec_id=spec.id, task_id=task.id,
                              gate_type=GateType.DESIGN_APPROVAL, prompt_md="x")

    assert db.get_task(task.id).status is TaskStatus.RUNNING


def test_block_task_on_gate_writes_both(db):
    spec = _spec(db)
    task = _task(db, spec, "architect", TaskStatus.RUNNING)

    gate = db.block_task_on_gate(spec_id=spec.id, task_id=task.id,
                                 gate_type=GateType.DESIGN_APPROVAL,
                                 prompt_md="x")

    assert db.get_task(task.id).status is TaskStatus.BLOCKED_ON_REVIEW
    [stored] = db.list_gates_for_spec(spec.id, GateType.DESIGN_APPROVAL)
    assert stored.id == gate.id and stored.status is GateStatus.PENDING
    assert stored.task_id == task.id


def test_a_clarification_and_its_spec_status_are_one_commit(db, monkeypatch):
    spec = _spec(db)
    monkeypatch.setattr(db, "create_gate", lambda **kw: (_ for _ in ()).throw(
        RuntimeError("killed before the gate")))

    class Clarify:
        questions = ["which repo?"]

    with pytest.raises(RuntimeError):
        planning._emit_clarification(db, spec, Clarify())

    assert db.get_spec(spec.id).status is SpecStatus.EXECUTING


def test_a_nested_transaction_commits_with_the_outer_one(db):
    spec = _spec(db)
    with db.transaction():
        a = _task(db, spec, "architect")
        with db.transaction():
            b = _task(db, spec, "implementer")
    assert {t.id for t in db.list_tasks_for_spec(spec.id)} == {a.id, b.id}
    # and the next transaction on this thread is a fresh outermost one
    c = _task(db, spec, "reviewer")
    assert db.get_task(c.id) is not None


def test_a_failure_inside_a_nested_transaction_undoes_the_outer_one(db):
    spec = _spec(db)
    with pytest.raises(RuntimeError):
        with db.transaction():
            db.create_task(spec_id=spec.id, agent="a", role="architect",
                           title="t")
            with db.transaction():
                raise RuntimeError("inner")
    assert db.list_tasks_for_spec(spec.id) == []
    # the connection is usable and not left inside a transaction
    assert _task(db, spec, "architect").status is TaskStatus.PENDING
