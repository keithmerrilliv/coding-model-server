"""An attempt whose tests cannot fail goes back; what good tests missed goes to the reviewer (DEV-1256)."""
from __future__ import annotations

from coding_model_autonomous import EventKind, GateType

from seam_fakes import PytestPass, Reply
from seam_harness import (
    approve_design, drive, events, implementer_reply, make_executing_spec, reviewer_reply, wait_at,
)

MISSED = "app.py:3: `if a < b:` -> `if a >= b:`"
WEAK = ("[mistakes] failed: the tests noticed only 1 of 12 deliberate mistakes in the new code, made one at a "
        f"time. So that they pass says little.\n[mistakes] not noticed: {MISSED}")
GOOD = ("[mistakes] 11 of 12 deliberate mistakes in the new code were noticed by the tests\n"
        f"[mistakes] not noticed: {MISSED}")


def _text(call):
    return "\n".join(m.get("content", "") for m in call.messages)


def test_weak_tests_cost_an_attempt_and_never_open_the_code_gate(db, model, runner):
    spec = make_executing_spec(db)
    approve_design(db, spec)
    model.always("implementer", Reply(implementer_reply()))
    runner.then(PytestPass(), PytestPass())
    runner.strengths.extend([WEAK, GOOD])

    out = drive(db, spec.id, model, wait_at(GateType.CODE_REVIEW), runner=runner)

    calls = model.calls_for("implementer")
    assert len(calls) == 2 and out.task("implementer").retry_count == 1
    told = _text(calls[1])
    assert "## The tests cannot fail as they should" in told and MISSED in told
    assert "## The code does not compile" not in told
    checks = events(db, spec.id, EventKind.TEST_RAN, phase="pre_gate_build_check")
    assert [(c["passed"], c["mistakes_noticed"], c["mistakes_tried"]) for c in checks] == [
        (False, 1, 12), (True, 11, 12)]
    reviews = [g for g in db.list_gates_for_spec(spec.id, GateType.CODE_REVIEW) if g.status.value == "pending"]
    assert len(reviews) == 1
    assert "11 of 12 deliberate mistakes" in reviews[0].prompt_md and MISSED in reviews[0].prompt_md


def test_the_reviewer_is_shown_what_no_test_noticed(db, model, runner):
    spec = make_executing_spec(db)
    approve_design(db, spec)
    model.always("implementer", Reply(implementer_reply()))
    model.always("reviewer", Reply(reviewer_reply()))
    runner.strengths.append(GOOD)

    drive(db, spec.id, model, wait_at(GateType.RELEASE_APPROVAL), runner=runner)

    told = _text(model.calls_for("reviewer")[-1])
    assert "## Mistakes no test noticed" in told and MISSED in told
