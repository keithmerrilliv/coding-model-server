"""DEV-684: a person's code-review rejection is one rejected gate, not two.

The daemon answered it by opening a second code_review gate, headed "Release
rejection — retry", rejected by "the pipeline" two seconds later with a copy
of the person's notes. Every rejection was counted twice and mirrored as its
own issue (last seen on spec_9c90fad4, gate_a466bf8f then gate_b947c75d).
"""
from __future__ import annotations

from coding_model_autonomous import GateType

from seam_fakes import Reply
from seam_harness import (
    approve_all, approve_design, drive, implementer_reply, make_executing_spec,
    rejected_gates, scripted, wait_at,
)

NOTES = "The role log line names the wrong role. Fix R2 and re-emit."


def _ready(db):
    spec = make_executing_spec(db)
    approve_design(db, spec)
    return spec


def _stop_at_second_review(decisions):
    """Answer the first code_review gate with *decisions*, stop at the next."""
    answer = scripted({GateType.CODE_REVIEW: decisions},
                      default=wait_at(GateType.CODE_REVIEW, otherwise=approve_all))
    return answer


def test_a_rejection_with_notes_leaves_one_rejected_gate(db, model, runner):
    spec = _ready(db)
    model.always("implementer", Reply(implementer_reply()))

    out = drive(db, spec.id, model, _stop_at_second_review([("rejected", NOTES)]),
                runner=runner)

    assert out.task("implementer").retry_count == 1
    rejected = rejected_gates(db, spec.id)
    assert len(rejected) == 1
    assert rejected[0].reviewer_notes == NOTES
    # The retry was still given the person's notes.
    retry_prompt = "\n".join(m["content"] for m in model.calls_for("implementer")[1].messages)
    assert NOTES in retry_prompt


def test_a_rejection_without_notes_keeps_its_stand_in_gate(db, model, runner):
    """With nothing to read on the person's gate, the retry would otherwise
    pick up whatever older rejected gate has notes."""
    spec = _ready(db)
    model.always("implementer", Reply(implementer_reply()))

    out = drive(db, spec.id, model, _stop_at_second_review([("rejected", None)]),
                runner=runner)

    assert out.task("implementer").retry_count == 1
    notes = [g.reviewer_notes for g in rejected_gates(db, spec.id)]
    assert "Rejected at the code review gate." in notes
