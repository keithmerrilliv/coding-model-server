"""DEV-1115: a runner that refuses the request itself is a configuration
fault, not an outage, and a real outage at the existing-file fetch backs off.

spec_c28ba931 and spec_7a8a3c25 (2026-12-20): the runner answered
``read_files HTTP 400: unknown repo 'video-pipeline' — register it in
/Users/km4/.config/coding-model-runner/repos.yml`` and the daemon classified it
as ``runner_outage`` with no cap, retrying every 5 s for 24 minutes (283 records
each) until a session registered the repo by hand.
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
import requests

from coding_model_autonomous import GateType, SpecStatus, TaskStatus
from coding_model_autonomous import outcome as _outcome
from coding_model_autonomous.context import RunnerOutage
from coding_model_autonomous.models import EventKind
from coding_model_autonomous.outcome import (
    FailureClass, Hooks, Outcome, classify_exception, dispose,
    outage_backoff_seconds, outage_wait_seconds, runner_fetch_failure,
    runner_refusal_status,
)
from coding_model_server.daemon import build_check, execution, spend_gate

UNKNOWN_REPO = (
    "read_files HTTP 400: {\"detail\":\"unknown repo 'video-pipeline' — "
    "register it in /Users/km4/.config/coding-model-runner/repos.yml\"}"
)
UNKNOWN_REF = "read_files HTTP 422: {\"detail\":\"unknown ref 'DEV-9-nope'\"}"
TRANSPORT = ("could not reach the runner's read path: "
             "HTTPConnectionPool(host='127.0.0.1', port=5050)")


@pytest.fixture(autouse=True)
def shipped_backoff(monkeypatch):
    """The shipped schedule, in case another test changed it."""
    monkeypatch.setattr(_outcome, "OUTAGE_BACKOFF_START", 5.0)
    monkeypatch.setattr(_outcome, "OUTAGE_BACKOFF_MAX", 300.0)
    monkeypatch.setattr(_outcome, "OUTAGE_SUMMARY_SECONDS", 1800.0)


@pytest.fixture
def db(tmp_path):
    from coding_model_autonomous.db import Database
    database = Database(db_path=tmp_path / "seam.sqlite",
                        workspace_root=tmp_path / "ws")
    yield database
    database.close_all()


@pytest.fixture
def spec_tasks(db):
    spec = db.create_spec(title="t", source_md_path="spec.md",
                          status=SpecStatus.EXECUTING)
    arch = db.create_task(spec_id=spec.id, agent="dense_architect",
                          role="architect", title="design")
    impl = db.create_task(spec_id=spec.id, agent="implementer",
                          role="implementer", title="implement")
    rev = db.create_task(spec_id=spec.id, agent="reviewer", role="reviewer",
                         title="test")
    db.update_task_status(arch.id, TaskStatus.DONE)
    return spec, db.get_task(impl.id), db.get_task(rev.id)


def hooks():
    return Hooks(max_retries=lambda: 5, synthesize=None,
                 reviewer_parse_retries=lambda: 1)


def classified(db, spec_id):
    return [json.loads(e.payload_json or "{}") for e in
            db.list_events_by_kind(spec_id=spec_id,
                                   kind=EventKind.FAILURE_CLASSIFIED,
                                   limit=200)]


def outage(detail=TRANSPORT):
    return runner_fetch_failure("implementer", detail)


class TestRefusalStatus:
    def test_request_naming_4xx_is_a_refusal(self):
        assert runner_refusal_status(UNKNOWN_REPO) == 400
        assert runner_refusal_status(UNKNOWN_REF) == 422
        assert runner_refusal_status("read_files HTTP 401: bad key") == 401

    def test_transient_4xx_and_5xx_are_not(self):
        assert runner_refusal_status("read_files HTTP 408: timeout") is None
        assert runner_refusal_status("read_files HTTP 429: slow down") is None
        assert runner_refusal_status("read_files HTTP 500: boom") is None
        assert runner_refusal_status("read_files HTTP 503: busy") is None

    def test_transport_and_other_problems_are_not(self):
        assert runner_refusal_status(TRANSPORT) is None
        assert runner_refusal_status(
            "runner has no /v1/read_files route (needs redeploy)") is None
        assert runner_refusal_status("") is None
        assert runner_refusal_status(None) is None


class TestClassification:
    def test_unknown_repo_is_a_config_fault_parked_at_once(self):
        f = classify_exception(RunnerOutage(UNKNOWN_REPO), role="architect")
        assert f.cls is FailureClass.RUNNER_CONFIG
        assert f.outcome is Outcome.NO_VERDICT
        assert f.phase == "existing_fetch" and f.cap == 0
        assert f.source == "runner" and f.detail == UNKNOWN_REPO
        assert f.extra == {"status": 400}
        assert f.exc_type == "RunnerOutage"

    def test_transport_stays_an_uncapped_outage(self):
        """DEV-620 is unchanged: a powered-off Mac is waited for."""
        f = classify_exception(RunnerOutage(TRANSPORT), role="architect")
        assert f.cls is FailureClass.RUNNER_OUTAGE
        assert f.phase == "existing_fetch" and f.cap is None

    def test_by_name_still_classifies(self):
        class RunnerOutageAtImplement(RuntimeError):
            ...
        f = classify_exception(RunnerOutageAtImplement(UNKNOWN_REF),
                               role="implementer")
        assert f.cls is FailureClass.RUNNER_CONFIG
        g = classify_exception(RunnerOutageAtImplement("down"),
                               role="implementer")
        assert g.cls is FailureClass.RUNNER_OUTAGE and g.cap is None

    def test_build_check_outage_keeps_its_cap(self):
        f = runner_fetch_failure("implementer", TRANSPORT, phase="build_check")
        assert f.cls is FailureClass.RUNNER_OUTAGE and f.cap == 3


class TestConfigFaultParks:
    def test_first_refusal_parks_with_the_runner_message(self, db, spec_tasks):
        spec, impl, _ = spec_tasks
        db.update_task_status(impl.id, TaskStatus.RUNNING)
        d = dispose(db, spec, db.get_task(impl.id),
                    runner_fetch_failure("implementer", UNKNOWN_REPO), hooks())
        assert d.action == "park" and d.consecutive == 1
        task = db.get_task(impl.id)
        assert task.status == TaskStatus.BLOCKED_ON_REVIEW
        assert task.retry_count == 0
        gates = db.list_gates_for_spec(spec.id, GateType.CLARIFICATION)
        assert len(gates) == 1 and gates[0].task_id == impl.id
        prompt = gates[0].prompt_md
        assert "Configuration gate" in prompt
        assert UNKNOWN_REPO in prompt
        assert "repos.yml" in prompt and "no retry was charged" in prompt
        assert "Infrastructure gate" not in prompt
        (ev,) = classified(db, spec.id)
        assert ev["cls"] == "runner_config" and ev["disposition"] == "park"
        assert ev["cap"] == 0 and ev["status"] == 400
        assert db.get_spec(spec.id).status == SpecStatus.EXECUTING

    def test_a_refusal_after_approval_parks_again_at_once(self, db, spec_tasks):
        spec, impl, _ = spec_tasks
        f = runner_fetch_failure("implementer", UNKNOWN_REPO)
        assert dispose(db, spec, db.get_task(impl.id), f, hooks()).action == "park"
        (gate,) = db.list_gates_for_spec(spec.id, GateType.CLARIFICATION)
        db.respond_to_gate(gate.id, "approved", notes="registered it",
                           responded_by=("human", "operator"))
        db.update_task_status(impl.id, TaskStatus.PENDING)
        d = dispose(db, spec, db.get_task(impl.id), f, hooks())
        assert d.action == "park" and d.consecutive == 1
        assert len(db.list_gates_for_spec(spec.id, GateType.CLARIFICATION)) == 2

    def test_the_fetch_requeue_helper_classifies(self, db, spec_tasks):
        spec, impl, _ = spec_tasks
        build_check._requeue_implement_for_runner_outage(
            db, spec, db.get_task(impl.id), UNKNOWN_REPO)
        assert db.get_task(impl.id).status == TaskStatus.BLOCKED_ON_REVIEW
        assert classified(db, spec.id)[0]["cls"] == "runner_config"

    def test_the_fetch_requeue_helper_still_waits_on_an_outage(self, db, spec_tasks):
        spec, impl, _ = spec_tasks
        for _ in range(3):
            build_check._requeue_implement_for_runner_outage(
                db, spec, db.get_task(impl.id), TRANSPORT)
        assert db.get_task(impl.id).status == TaskStatus.PENDING
        assert db.list_gates_for_spec(spec.id) == []
        assert {e["cls"] for e in classified(db, spec.id)} == {"runner_outage"}


class TestBackoff:
    def test_schedule_doubles_to_five_minutes(self):
        assert outage_backoff_seconds(0) == 0.0
        assert [outage_backoff_seconds(n) for n in range(1, 8)] == [
            5.0, 10.0, 20.0, 40.0, 80.0, 160.0, 300.0]
        assert outage_backoff_seconds(1000) == 300.0

    def test_wait_runs_from_the_requeue(self, db, spec_tasks):
        spec, impl, _ = spec_tasks
        dispose(db, spec, db.get_task(impl.id), outage(), hooks())
        task = db.get_task(impl.id)
        assert outage_wait_seconds(db, spec.id, task, task.updated_at) == 5.0
        assert outage_wait_seconds(
            db, spec.id, task, task.updated_at + timedelta(seconds=2)) == 3.0
        assert outage_wait_seconds(
            db, spec.id, task, task.updated_at + timedelta(seconds=6)) == 0.0
        dispose(db, spec, task, outage(), hooks())
        task = db.get_task(impl.id)
        assert outage_wait_seconds(
            db, spec.id, task, task.updated_at + timedelta(seconds=6)) == 4.0

    def test_no_wait_after_any_other_record(self, db, spec_tasks):
        spec, impl, _ = spec_tasks
        dispose(db, spec, db.get_task(impl.id), outage(), hooks())
        dispose(db, spec, db.get_task(impl.id),
                classify_exception(requests.Timeout("t"), role="implementer"),
                hooks())
        task = db.get_task(impl.id)
        assert outage_wait_seconds(db, spec.id, task, task.updated_at) == 0.0

    def test_no_wait_without_records(self, db, spec_tasks):
        spec, impl, _ = spec_tasks
        task = db.get_task(impl.id)
        assert outage_wait_seconds(db, spec.id, task, task.updated_at) == 0.0

    def test_no_wait_once_the_attempt_advances(self, db, spec_tasks):
        spec, impl, _ = spec_tasks
        dispose(db, spec, db.get_task(impl.id), outage(), hooks())
        db.increment_task_retry(impl.id)
        task = db.get_task(impl.id)
        assert outage_wait_seconds(db, spec.id, task, task.updated_at) == 0.0

    def test_the_tick_does_not_start_a_waiting_task(self, db, spec_tasks,
                                                    monkeypatch):
        spec, impl, _ = spec_tasks
        started = []
        monkeypatch.setattr(execution, "_start_task",
                            lambda db, spec, task: started.append(task.id))
        monkeypatch.setattr(spend_gate, "blocked", lambda db, spec: False)
        dispose(db, spec, db.get_task(impl.id), outage(), hooks())
        execution._process_executing(db, db.get_spec(spec.id))
        assert started == []
        monkeypatch.setattr(_outcome, "OUTAGE_BACKOFF_START", 0.0)
        execution._process_executing(db, db.get_spec(spec.id))
        assert started == [impl.id]


class TestFewerRecords:
    def test_repeats_at_the_ceiling_are_not_recorded(self, db, spec_tasks):
        spec, impl, _ = spec_tasks
        for _ in range(7):
            d = dispose(db, spec, db.get_task(impl.id), outage(), hooks())
            assert d.action == "requeue"
        assert len(classified(db, spec.id)) == 7
        assert classified(db, spec.id)[0]["consecutive"] == 7
        for _ in range(5):
            d = dispose(db, spec, db.get_task(impl.id), outage(), hooks())
            assert d.action == "requeue"
            assert db.get_task(impl.id).status == TaskStatus.PENDING
        assert len(classified(db, spec.id)) == 7
        assert db.list_gates_for_spec(spec.id) == []

    def test_addresses_do_not_count_as_a_new_signature(self, db, spec_tasks):
        spec, impl, _ = spec_tasks
        for i in range(9):
            dispose(db, spec, db.get_task(impl.id),
                    outage(f"could not reach the runner's read path: "
                           f"<HTTPConnection object at 0x7f{i:04x}>"), hooks())
        assert len(classified(db, spec.id)) == 7

    def test_a_changed_signature_is_recorded(self, db, spec_tasks):
        spec, impl, _ = spec_tasks
        for _ in range(8):
            dispose(db, spec, db.get_task(impl.id), outage(), hooks())
        assert len(classified(db, spec.id)) == 7
        dispose(db, spec, db.get_task(impl.id),
                outage("read_files HTTP 503: busy"), hooks())
        events = classified(db, spec.id)
        assert len(events) == 8
        assert events[0]["detail"] == "read_files HTTP 503: busy"

    def test_a_summary_is_recorded_after_the_interval(self, db, spec_tasks,
                                                      monkeypatch):
        spec, impl, _ = spec_tasks
        for _ in range(8):
            dispose(db, spec, db.get_task(impl.id), outage(), hooks())
        assert len(classified(db, spec.id)) == 7
        monkeypatch.setattr(_outcome, "OUTAGE_SUMMARY_SECONDS", 0.0)
        dispose(db, spec, db.get_task(impl.id), outage(), hooks())
        events = classified(db, spec.id)
        assert len(events) == 8
        assert events[0]["summary"] is True
        assert isinstance(events[0]["unrecorded_for_s"], int)
        assert events[0]["disposition"] == "requeue"
        assert events[0]["cap"] is None
