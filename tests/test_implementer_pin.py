"""DEV-989: AUTONOMOUS_IMPLEMENTER_PIN gives every implementer attempt to one agent.

The evals of `ornith` judged free-form answers. To see it in the pipeline, a
spec has to be implemented by it and by nothing else: the architect's
recommendation picks attempt 0 and every retry changes model, so an ordinary
run measures the rotation, not an agent.
"""
import json

import pytest

from coding_model_autonomous import retry_policy as rp
from coding_model_autonomous.models import EventKind, SpecStatus
from coding_model_autonomous.outcome import (
    Failure, FailureClass, _record, sole_fit_repeats,
)

CHAIN = ["implementer", "fast_implementer", "ornith", "deep_implementer"]
WINDOWS = {"implementer": 65_536, "fast_implementer": 65_536,
           "ornith": 65_536, "deep_implementer": 262_144}


@pytest.fixture
def attempt(db, monkeypatch):
    monkeypatch.setattr(rp, "_IMPLEMENTER_ROTATION", list(CHAIN))
    monkeypatch.setattr(rp, "ROTATION_RANDOM_FRACTION", 0.0)
    spec = db.create_spec(title="demo", source_md_path="spec.md",
                          status=SpecStatus.EXECUTING)
    task = db.create_task(spec_id=spec.id, agent="implementer",
                          role="implementer", title="impl")
    spec_dir = db.spec_dir(spec.id)
    spec_dir.mkdir(parents=True, exist_ok=True)

    def at_retry(n):
        for _ in range(n - db.get_task(task.id).retry_count):
            db.increment_task_retry(task.id)
        return db.get_task(task.id)
    return db, spec, spec_dir, at_retry


def _choose(db, spec, spec_dir, task):
    return rp.choose_agent(db, spec.id, task, spec_dir,
                           default_agent="implementer",
                           completion_tokens=8_000, window_of=WINDOWS.get)


def test_unset_the_rotation_is_the_rotation(attempt):
    """Negative control: the default changes nothing."""
    db, spec, spec_dir, at_retry = attempt
    assert rp.IMPLEMENTER_PIN == ""
    assert rp.rotation() == CHAIN
    assert [_choose(db, spec, spec_dir, at_retry(n)).agent
            for n in (0, 1, 2)] == CHAIN[:3]


def test_pinned_every_attempt_goes_to_the_pin(attempt, monkeypatch):
    db, spec, spec_dir, at_retry = attempt
    monkeypatch.setattr(rp, "IMPLEMENTER_PIN", "ornith")
    assert rp.rotation() == ["ornith"]
    for n in (0, 1, 2, 3):
        c = _choose(db, spec, spec_dir, at_retry(n))
        assert (c.agent, c.assignment) == ("ornith", "pinned"), n


def test_the_pin_beats_the_architects_recommendation(attempt, monkeypatch):
    db, spec, spec_dir, at_retry = attempt
    (spec_dir / "complexity.json").write_text(
        json.dumps({"tier": "low", "recommended_agent": "fast_implementer"}))
    assert _choose(db, spec, spec_dir, at_retry(0)).agent == "fast_implementer"
    monkeypatch.setattr(rp, "IMPLEMENTER_PIN", "ornith")
    assert _choose(db, spec, spec_dir, at_retry(0)).agent == "ornith"


def test_the_pin_beats_the_window_filter_and_the_random_arm(attempt, monkeypatch):
    """A prompt only deep_implementer holds would be a sole fit on it, and the
    random arm draws from the whole rotation. Neither moves a pinned run."""
    db, spec, spec_dir, at_retry = attempt
    db.record_event(EventKind.AGENT_RAN, spec_id=spec.id,
                    payload={"role": "implementer", "agent": "implementer",
                             "prompt_tokens": 150_000, "calls": 1})
    assert _choose(db, spec, spec_dir, at_retry(1)).agent == "deep_implementer"
    monkeypatch.setattr(rp, "IMPLEMENTER_PIN", "ornith")
    monkeypatch.setattr(rp, "ROTATION_RANDOM_FRACTION", 1.0)
    assert rp.random_rotation_pick() is None
    assert _choose(db, spec, spec_dir, at_retry(1)).agent == "ornith"


def test_pinned_no_other_agent_is_injected(attempt, monkeypatch):
    """DEV-631 swaps in the next agent when a dispatch would repeat an earlier
    one on every lever. A pinned chain has no next agent."""
    db, spec, spec_dir, at_retry = attempt

    def plan_for(task):
        return rp.plan_attempt(db, spec.id, task, role="implementer",
                               agent="ornith", feedback="fb",
                               prompt_inputs=("d", ""), strategy={})
    first = plan_for(at_retry(0))
    rp.record_attempt_plan(db, spec.id, at_retry(0), first)
    task = at_retry(1)
    repeat, prior = plan_for(task), rp.previous_plans(db, spec.id, task.id)
    assert rp.inject_difference(repeat, prior).agent != "ornith"   # unpinned
    monkeypatch.setattr(rp, "IMPLEMENTER_PIN", "ornith")
    assert rp.inject_difference(repeat, prior) is None


def test_a_pinned_agents_second_identical_failure_is_invariant(attempt):
    """A chain of one is DEV-676's sole fit: there is no second model to pull,
    so the repeat counts toward synthesis exactly as a sole fit's does."""
    db, spec, spec_dir, at_retry = attempt
    task = at_retry(0)
    plan = rp.plan_attempt(db, spec.id, task, role="implementer", agent="ornith",
                           feedback="fb", prompt_inputs=("d", ""), strategy={},
                           assignment="pinned")
    rp.record_attempt_plan(db, spec.id, task, plan)
    failure = Failure(FailureClass.PARSE_FAILURE, "implementer", "parse",
                      "1 planned implement output(s) not produced: tests/test_x.py",
                      phase="", extra={"agent": "ornith"})
    assert sole_fit_repeats(db, spec.id, task, failure) == 1
    _record(db, spec, task, failure, "charge", 0)
    assert sole_fit_repeats(db, spec.id, task, failure) == 2


def test_the_rationale_names_the_pin(attempt):
    db, spec, spec_dir, at_retry = attempt
    task = at_retry(0)
    first = rp.plan_attempt(db, spec.id, task, role="implementer", agent="ornith",
                            feedback="", prompt_inputs=("d", ""), strategy={},
                            assignment="pinned")
    rp.record_attempt_plan(db, spec.id, task, first)
    task = at_retry(1)
    second = rp.plan_attempt(db, spec.id, task, role="implementer",
                             agent="ornith", feedback="fb",
                             prompt_inputs=("d", ""), strategy={},
                             assignment="pinned")
    planned = rp.record_attempt_plan(db, spec.id, task, second,
                                     rp.previous_plans(db, spec.id, task.id))
    assert "AUTONOMOUS_IMPLEMENTER_PIN" in planned["rationale"]


def test_the_daemon_refuses_a_pin_the_roster_does_not_hold(monkeypatch):
    """Checked before the task database is opened, so a typo costs a start,
    not a spec."""
    from coding_model_server import orchestrator_daemon as d
    assert d._implementer_pin_is_usable()                 # unset
    monkeypatch.setattr(rp, "IMPLEMENTER_PIN", "ornith")
    assert d._implementer_pin_is_usable()
    monkeypatch.setattr(rp, "IMPLEMENTER_PIN", "no_such_agent")
    assert not d._implementer_pin_is_usable()
    monkeypatch.setattr(d, "Database", lambda *a, **k: pytest.fail(
        "the database was opened before the pin was checked"))
    assert d.main() == 1
