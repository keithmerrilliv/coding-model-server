"""DEV-973: a spec's total spend has a ceiling, checked between tasks.

Crossing it opens a gate of its own type and an event of its own kind;
nothing is charged to an agent. Approving goes on under a higher ceiling,
rejecting cancels the spec, and a spec with no ceiling behaves as before.
"""
import pytest

from coding_model_autonomous import gate_policy as gp
from coding_model_autonomous import spend
from coding_model_autonomous.models import EventKind, GateStatus, GateType, SpecStatus, TaskStatus
from coding_model_server.daemon import execution, spend_gate


@pytest.fixture
def running(db, monkeypatch):
    for name in (spend.TOKENS_ENV, spend.MINUTES_ENV, gp.POLICY_ENABLED_ENV):
        monkeypatch.delenv(name, raising=False)
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    db.update_spec_status(spec.id, SpecStatus.EXECUTING)
    task = db.create_task(spec_id=spec.id, agent="implementer", role="implementer", title="b")
    return db.get_spec(spec.id), task


def _call(db, spec, *, prompt=0, completion=0, minutes=0.0, kind=EventKind.AGENT_RAN, **extra):
    db.record_event(kind, spec_id=spec.id, payload={
        "role": "implementer", "prompt_tokens": prompt, "completion_tokens": completion,
        "duration_ms": int(minutes * 60000), **extra})


def _ceiling_gates(db, spec):
    return db.list_gates_for_spec(spec.id, GateType.SPEND_CEILING)


class TestSpend:
    def test_it_totals_model_calls_and_nothing_else(self, db, running):
        spec, _ = running
        _call(db, spec, prompt=1000, completion=200, minutes=2)
        _call(db, spec, prompt=500, completion=50, minutes=1, kind=EventKind.PLANNER_RAN)
        _call(db, spec, prompt=9999, completion=9999, minutes=99, model_call=False)
        db.record_event(EventKind.PLANNER_RAN, spec_id=spec.id,
                        payload={"transient_error": "RunnerOutage", "no_verdict": True})
        assert spend.spend_of(db, spec.id) == spend.Spend(calls=2, tokens=1750, model_minutes=3.0)

    def test_a_spec_with_no_ceiling_is_never_blocked(self, db, running):
        spec, _ = running
        _call(db, spec, prompt=10_000_000, minutes=10_000)
        assert spend_gate.blocked(db, spec) is False
        assert _ceiling_gates(db, spec) == []

    def test_precedence_spec_then_environment_then_tier(self, db, running, monkeypatch):
        spec, _ = running
        tier = {"tokens": 300, "model_minutes": 3}
        assert spend.ceiling_for(db, spec.id, tier_default=tier).tokens == 300
        monkeypatch.setenv(spend.TOKENS_ENV, "200")
        assert spend.ceiling_for(db, spec.id, tier_default=tier).tokens == 200
        spend.set_ceiling(db, spec.id, spend.Ceiling(tokens=100), ("human", "keith"))
        got = spend.ceiling_for(db, spec.id, tier_default=tier)
        assert (got.tokens, got.model_minutes) == (100, None)

    def test_raised_ceiling_reads_notes_or_grows_by_its_own_size(self):
        spent = spend.Spend(calls=3, tokens=120, model_minutes=6.0)
        prev = spend.Ceiling(tokens=100, model_minutes=5)
        grown = spend.raised_ceiling("carry on", spent, prev)
        assert (grown.tokens, grown.model_minutes) == (220, 11.0)
        named = spend.raised_ceiling("tokens=400,000 minutes: 90", spent, prev)
        assert (named.tokens, named.model_minutes) == (400000, 90.0)
        only_tokens = spend.raised_ceiling(None, spent, spend.Ceiling(tokens=100))
        assert (only_tokens.tokens, only_tokens.model_minutes) == (220, None)


class TestTheStop:
    def test_crossing_opens_its_own_gate_and_event_and_starts_nothing(self, db, running, monkeypatch):
        spec, task = running
        started = []
        monkeypatch.setattr(execution, "_start_task", lambda *a: started.append(a))
        spend.set_ceiling(db, spec.id, spend.Ceiling(tokens=1000), ("human", "keith"))
        _call(db, spec, prompt=900, completion=200, minutes=4)

        execution._process_executing(db, spec)

        assert started == []
        (gate,) = _ceiling_gates(db, spec)
        assert gate.status is GateStatus.PENDING and gate.task_id is None
        assert "1,100" in gate.prompt_md and "1,000" in gate.prompt_md
        (event,) = db.list_events_by_kind(spec_id=spec.id, kind=EventKind.SPEND_CEILING_REACHED)
        assert event.payload["tokens"] == 1100 and event.payload["ceiling_tokens"] == 1000
        assert event.gate_id == gate.id
        # Not a failure, and nobody is charged for it.
        assert db.count_events(spec_id=spec.id, kind=EventKind.FAILURE_CLASSIFIED) == 0
        assert db.get_task(task.id).status is TaskStatus.PENDING
        assert db.get_task(task.id).retry_count == 0

        # It waits: a second tick opens no second gate.
        execution._process_executing(db, spec)
        assert len(_ceiling_gates(db, spec)) == 1 and started == []

    def test_under_the_ceiling_the_task_starts(self, db, running, monkeypatch):
        spec, _ = running
        started = []
        monkeypatch.setattr(execution, "_start_task", lambda *a: started.append(a))
        spend.set_ceiling(db, spec.id, spend.Ceiling(tokens=1000), ("human", "keith"))
        _call(db, spec, prompt=500, completion=100)
        execution._process_executing(db, spec)
        assert len(started) == 1 and _ceiling_gates(db, spec) == []

    def test_minutes_stop_it_too(self, db, running):
        spec, _ = running
        spend.set_ceiling(db, spec.id, spend.Ceiling(model_minutes=5), ("human", "keith"))
        _call(db, spec, minutes=5.5)
        assert spend_gate.blocked(db, spec) is True
        assert "model minutes" in _ceiling_gates(db, spec)[0].prompt_md

    def test_approving_goes_on_under_a_higher_ceiling(self, db, running, monkeypatch):
        spec, _ = running
        started = []
        monkeypatch.setattr(execution, "_start_task", lambda *a: started.append(a))
        spend.set_ceiling(db, spec.id, spend.Ceiling(tokens=1000), ("human", "keith"))
        _call(db, spec, prompt=1100)
        execution._process_executing(db, spec)
        (gate,) = _ceiling_gates(db, spec)
        db.respond_to_gate(gate.id, "approved", notes="tokens=5000", responded_by=("human", "keith"))

        execution._process_executing(db, spec)

        assert len(started) == 1
        # DEV-1055: the gate keeps the answer it was given.
        assert db.get_gate(gate.id).status is GateStatus.APPROVED
        assert spend_gate.ceiling_of(db, spec.id).tokens == 5000
        # And the new ceiling stops it again when reached.
        _call(db, spec, prompt=4000)
        execution._process_executing(db, spec)
        assert len(started) == 1
        assert [g.status for g in _ceiling_gates(db, spec)] == [GateStatus.APPROVED,
                                                               GateStatus.PENDING]

    def test_an_approval_is_applied_once_across_passes_and_restarts(self, db, running, monkeypatch):
        """Without notes a raise adds the ceiling's own size on top of what is
        spent, so applying one approval twice would raise it twice."""
        spec, _ = running
        monkeypatch.setattr(execution, "_start_task", lambda *a: None)
        spend.set_ceiling(db, spec.id, spend.Ceiling(tokens=1000), ("human", "keith"))
        _call(db, spec, prompt=1100)
        execution._process_executing(db, spec)
        (gate,) = _ceiling_gates(db, spec)
        db.respond_to_gate(gate.id, "approved", responded_by=("human", "keith"))

        execution._process_executing(db, spec)
        first = spend_gate.ceiling_of(db, spec.id).tokens
        _call(db, spec, prompt=100)                 # more spend, still under it
        for _ in range(3):                          # later passes; a restart reads the same store
            assert spend_gate.blocked(db, spec) is False

        assert spend_gate.ceiling_of(db, spec.id).tokens == first == 2100
        raises = [e for e in db.list_events_by_kind(
            spec_id=spec.id, kind=EventKind.SPEND_CEILING_SET, limit=50)
            if (e.payload or {}).get("gate_id") == gate.id]
        assert len(raises) == 1
        answers = [e for e in db.list_events_by_kind(
            spec_id=spec.id, kind=EventKind.GATE_RESPONDED, limit=50) if e.gate_id == gate.id]
        assert [(e.payload or {}).get("decision") for e in answers] == ["approved"]

    def test_rejecting_cancels_the_spec(self, db, running, monkeypatch):
        spec, task = running
        monkeypatch.setattr(execution, "_start_task", lambda *a: pytest.fail("started"))
        spend.set_ceiling(db, spec.id, spend.Ceiling(tokens=1000), ("human", "keith"))
        _call(db, spec, prompt=1100)
        execution._process_executing(db, spec)
        (gate,) = _ceiling_gates(db, spec)
        db.respond_to_gate(gate.id, "rejected", responded_by=("human", "keith"))
        execution._process_executing(db, spec)
        assert db.get_spec(spec.id).status is SpecStatus.CANCELLED
        assert db.get_task(task.id).status is TaskStatus.SKIPPED
        assert db.get_gate(gate.id).status is GateStatus.REJECTED    # DEV-1055
        assert spend_gate.blocked(db, spec) is True                  # and stays ended

    def test_the_tier_default_applies_only_while_the_policy_may_answer(self, db, running, monkeypatch):
        spec, _ = running
        policy = gp.load_policy(gp.DEFAULT_POLICY_PATH)
        gp.record_tier(db, spec.id, gp.Tier(gp.LOW, ("tests only",)), source="plan", policy=policy)
        _call(db, spec, prompt=policy.ceilings["low"]["tokens"] + 1)
        assert spend_gate.blocked(db, spec) is False
        monkeypatch.setenv(gp.POLICY_ENABLED_ENV, "1")
        assert spend_gate.ceiling_of(db, spec.id).source == "tier default"
        assert spend_gate.blocked(db, spec) is True

    def test_a_policy_responder_cannot_answer_the_ceiling_gate(self, db, running):
        spec, _ = running
        spend.set_ceiling(db, spec.id, spend.Ceiling(tokens=1), ("human", "keith"))
        _call(db, spec, prompt=5)
        spend_gate.blocked(db, spec)
        (gate,) = _ceiling_gates(db, spec)
        with pytest.raises(ValueError, match="may only approve"):
            db.respond_to_gate(gate.id, "approved", responded_by=("policy", "x@1"))


class TestShippedDefaults:
    def test_the_policy_file_ceilings_parse(self):
        policy = gp.load_policy(gp.DEFAULT_POLICY_PATH)
        for tier in (gp.LOW, gp.MEDIUM):
            assert spend.ceiling_from_mapping(policy.ceilings[tier], "tier default")

    @pytest.mark.parametrize("bad", [{"low": {"tokens": 0}}, {"low": {"dollars": 5}},
                                     {"low": {}}, {"high": {"tokens": 5}}, {"low": {"tokens": True}}])
    def test_a_bad_ceiling_refuses_the_policy_file(self, bad):
        import copy
        import yaml
        doc = copy.deepcopy(yaml.safe_load(gp.DEFAULT_POLICY_PATH.read_text()))
        doc["ceilings"] = bad
        with pytest.raises(gp.PolicyError, match="ceilings"):
            gp.parse_policy(doc)
