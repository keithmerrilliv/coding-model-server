"""DEV-624: context-aware dispatch and non-terminal dispatch refusals.

Run 19 rotated a 152K-token prompt onto moe_implementer's 116K window; run 21
v2's architect recommended fast_implementer (64K) for a 75K-token prompt.
Both dispatches drew a 413 and the exception killed each spec terminally in
under a minute. Dispatch now estimates fit and escalates to a window that
holds the prompt, and an HTTP refusal rotates like a parse failure instead
of failing the spec.
"""
import pytest
import requests

import coding_model_server.orchestrator_daemon as d
from coding_model_server.daemon import implementer_stage
from coding_model_server.daemon import code_generation
from coding_model_server.daemon import budgeting
from coding_model_autonomous import settings
from coding_model_autonomous import context as _context
from coding_model_autonomous.models import GateType, SpecStatus, TaskStatus
from coding_model_autonomous.outcome import (
    FailureClass, Outcome, classify_exception,
)


# ── ctx limits ───────────────────────────────────────────────────────────────

def test_known_agent_limits_come_from_config():
    assert budgeting._agent_ctx_limit("fast_implementer") == 65536
    assert budgeting._agent_ctx_limit("deep_implementer") == 262144


def test_alias_resolves_before_lookup(monkeypatch):
    from coding_model_server.config import Config
    monkeypatch.setitem(Config.AGENT_ALIASES, "legacy_planner", "dense_architect")
    assert budgeting._agent_ctx_limit("legacy_planner") == budgeting._agent_ctx_limit("dense_architect")


def test_unknown_agent_is_none():
    assert budgeting._agent_ctx_limit("no_such_agent") is None
    assert budgeting._agent_ctx_limit(None) is None


# ── the fit check ────────────────────────────────────────────────────────────

def _messages(chars: int):
    return [{"role": "system", "content": "s"},
            {"role": "user", "content": "x" * chars}]


def test_fitting_prompt_keeps_the_chosen_agent():
    got = budgeting._ctx_capable_agent("spec_t", "fast_implementer", _messages(30_000), 8_000)
    assert got == "fast_implementer"


def test_oversized_prompt_escalates_to_a_window_that_fits():
    """Run 21 v2's shape: ~300K chars (~100K tokens) + 32K completion needs
    ~132K — implementer and fast (64K) can't, moe (116K) can't, deep can."""
    got = budgeting._ctx_capable_agent("spec_t", "fast_implementer", _messages(300_000), 32_000)
    assert got == "deep_implementer"


def test_moderate_prompt_takes_the_first_fitting_rotation_agent():
    """~180K chars (~60K tokens) + 8K completion fits implementer's 64K —
    barely — so escalation from fast stops at the first fitting candidate."""
    got = budgeting._ctx_capable_agent("spec_t", "fast_implementer", _messages(160_000), 8_000)
    assert budgeting._agent_ctx_limit(got) >= 160_000 // 3 + 8_000


def test_unknown_agent_is_left_alone():
    got = budgeting._ctx_capable_agent("spec_t", "mystery_agent", _messages(900_000), 32_000)
    assert got == "mystery_agent"


def test_nothing_fits_is_refused_before_the_call():
    """DEV-633 changed this: DEV-624 dispatched to the largest window "for a
    definitive answer", which is a guaranteed 413 — and, under DEV-629, five
    no-verdict round-trips to learn what the sum already knew. The allocator
    refuses before the call and the task parks."""
    with pytest.raises(_context.PromptTooLarge) as exc:
        budgeting._ctx_capable_agent("spec_t", "fast_implementer",
                             _messages(2_000_000), 32_000)
    # The message has to name the numbers an operator needs to act.
    assert "262144" in str(exc.value)


def test_refusal_classifies_as_a_no_verdict_park():
    """It is pattern-1 no-verdict, not a verdict on code never generated —
    and it is capped at one, because the next attempt computes the same sum."""
    failure = classify_exception(_context.PromptTooLarge("too big"),
                                 role="implementer")
    assert failure.cls is FailureClass.PROMPT_TOO_LARGE
    assert failure.outcome is Outcome.NO_VERDICT
    assert failure.rotate is False          # every window was already tried
    assert failure.cap == 1


# ── dispatch refusal rotates, never terminal ─────────────────────────────────


def _spec_with_task(db):
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    spec_dir = db.spec_dir(spec.id)
    spec_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "spec.md").write_text("# Spec")
    (spec_dir / "design.md").write_text("# Design")
    task = db.create_task(spec_id=spec.id, agent="implementer",
                          role="implementer", title="impl")
    db.update_task_status(task.id, TaskStatus.RUNNING)
    return spec, task, spec_dir


def _boom(*a, **k):
    raise requests.HTTPError(
        "413 Client Error: Request Entity Too Large for url: x")


def test_http_refusal_is_no_verdict(db, monkeypatch):
    """DEV-624 → DEV-629: a refused request judged nothing. The task goes back
    to PENDING with its budget untouched; a 4xx also advances the rotation
    so the next dispatch reaches an agent with a bigger window."""
    spec, task, spec_dir = _spec_with_task(db)
    monkeypatch.setattr(code_generation, "_generate_implementation", _boom)

    implementer_stage._run_implementer(db, db.get_spec(spec.id), db.get_task(task.id), spec_dir)

    after = db.get_task(task.id)
    assert after.status == TaskStatus.PENDING
    assert after.retry_count == 0
    assert db.get_spec(spec.id).status != SpecStatus.FAILED
    assert not [g for g in db.list_gates_for_spec(spec.id)
                if g.gate_type is GateType.CODE_REVIEW]
    ev = db.list_events_by_kind(spec_id=spec.id, kind=d.EventKind.FAILURE_CLASSIFIED)
    payload = ev[0].payload
    assert payload["cls"] == "http_refusal" and payload["outcome"] == "no_verdict"


def test_refusal_with_exhausted_budget_still_does_not_fail(db, monkeypatch):
    """The budget is for verdicts; a refusal at retry 5/5 is still nothing
    judged and must not end the spec (DEV-629)."""
    spec, task, spec_dir = _spec_with_task(db)
    for _ in range(settings.MAX_RETRIES):
        db.increment_task_retry(task.id)
    monkeypatch.setattr(code_generation, "_generate_implementation", _boom)

    implementer_stage._run_implementer(db, db.get_spec(spec.id), db.get_task(task.id), spec_dir)

    assert db.get_task(task.id).status == TaskStatus.PENDING
    assert db.get_task(task.id).retry_count == settings.MAX_RETRIES
    assert db.get_spec(spec.id).status is not SpecStatus.FAILED
