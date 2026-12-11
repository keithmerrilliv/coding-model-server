"""The spend ceiling's stop (DEV-973).

Checked between tasks, never during a call: a generation in flight always
finishes. Crossing the ceiling opens a gate of its own type and records an
event of its own kind, so the stop is never charged to an agent or counted
as a failure. Approve the gate to go on under a higher ceiling; reject it to
cancel the spec.
"""
from __future__ import annotations

import logging

from coding_model_autonomous import gate_policy, spend
from coding_model_autonomous.db import Database, SpecAlreadyTerminal
from coding_model_autonomous.gate_policy import PolicyError
from coding_model_autonomous.models import EventKind, GateStatus, GateType, Spec
from coding_model_server.daemon import common

logger = logging.getLogger(__name__)


def _tier_default(db: Database, spec_id: str) -> "dict | None":
    """The policy file's ceiling for the spec's tier. It applies only while
    the policy may answer gates: a spec whose every gate a person answers has
    that person watching its cost, as before."""
    if not gate_policy.policy_answers_enabled():
        return None
    try:
        policy = gate_policy.load_policy()
    except PolicyError:
        return None
    tier = gate_policy.effective_tier(db, spec_id)
    return policy.ceilings.get(tier.tier) if tier is not None else None


def ceiling_of(db: Database, spec_id: str) -> spend.Ceiling:
    return spend.ceiling_for(db, spec_id, tier_default=_tier_default(db, spec_id))


def _prompt(spec: Spec, spent: spend.Spend, ceiling: spend.Ceiling, why: str) -> str:
    return (
        f"## Spend ceiling reached: {spec.title}\n\n"
        f"Spec ID: `{spec.id}`\n\n"
        f"This spec has reached its spend ceiling ({ceiling.source}): {why}.\n\n"
        f"| | Spent | Ceiling |\n| --- | --- | --- |\n"
        f"| Tokens | {spent.tokens:,} | {f'{ceiling.tokens:,}' if ceiling.tokens is not None else 'none'} |\n"
        f"| Model minutes | {spent.model_minutes:.1f} | "
        f"{f'{ceiling.model_minutes:g}' if ceiling.model_minutes is not None else 'none'} |\n"
        f"| Model calls | {spent.calls} | |\n\n"
        f"Nothing failed and no agent is charged. The next task has not started.\n\n"
        f"**Approve** to go on. Name new limits in the notes "
        f"(`tokens=400000 minutes=90`); a limit you do not name grows by its "
        f"current size on top of what is spent. **Reject** to cancel the spec.\n")


def blocked(db: Database, spec: Spec) -> bool:
    """True when the spec must not start its next task: it is at a pending
    ceiling gate, has just reached its ceiling, or was cancelled at one."""
    gate = common._latest_gate_of_type(db, spec.id, GateType.SPEND_CEILING)
    if gate is not None and gate.status is GateStatus.PENDING:
        return True
    # An answered gate keeps the answer it was given (DEV-1055). Each answer
    # is acted on once by what it leaves behind, not by rewriting the gate to
    # "cancelled": a rejection ends the spec, and a spec that has ended is not
    # ended again; an approval's raise names the gate it answered.
    if gate is not None and gate.status is GateStatus.REJECTED:
        try:
            db.cancel_spec(spec.id, reason="rejected at the spend ceiling gate", by="operator")
            logger.warning("spec %s: spend ceiling gate rejected — cancelling the spec", spec.id)
        except SpecAlreadyTerminal:
            pass
        return True
    spent = spend.spend_of(db, spec.id)
    if (gate is not None and gate.status is GateStatus.APPROVED
            and not spend.raised_by_gate(db, spec.id, gate.id)):
        previous = ceiling_of(db, spec.id)
        raised = spend.raised_ceiling(gate.reviewer_notes, spent, previous)
        spend.set_ceiling(db, spec.id, raised,
                          (gate.responded_by_kind or "unknown", gate.responded_by_name or "?"),
                          reason="approved at the spend ceiling gate", gate_id=gate.id)
        logger.info("spec %s: spend ceiling raised to %s", spec.id, raised.describe())
    ceiling = ceiling_of(db, spec.id)
    why = spend.crossed(spent, ceiling) if ceiling else None
    if why is None:
        return False
    with db.transaction():
        opened = db.create_gate(spec_id=spec.id, gate_type=GateType.SPEND_CEILING,
                                prompt_md=_prompt(spec, spent, ceiling, why))
        db.record_event(
            EventKind.SPEND_CEILING_REACHED, spec_id=spec.id, gate_id=opened.id,
            payload={"tokens": spent.tokens, "model_minutes": round(spent.model_minutes, 2),
                     "calls": spent.calls, "ceiling_tokens": ceiling.tokens,
                     "ceiling_model_minutes": ceiling.model_minutes,
                     "ceiling_source": ceiling.source, "reason": why})
    logger.warning("spec %s: spend ceiling reached (%s) — gate %s opened, next task "
                   "not started", spec.id, why, opened.id)
    return True
