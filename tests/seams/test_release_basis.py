"""DEV-980: what the release gate records as its basis, end to end.

A policy rule answers a release gate only when the basis carries no caveat.
A reviewer that re-emits the implementer's test file byte for byte has the
write refused and changes nothing, so it leaves no caveat; a reviewer version
that differs does.
"""
import pytest

from coding_model_autonomous.models import EventKind, GateType

from seam_fakes import Reply
from seam_harness import (
    TEST_FILE, TEST_PATH, approve_all, architect_reply, design_review_reply,
    drive, implementer_reply, make_pending_plan_spec, planner_reply,
    reviewer_reply,
)


def _release_gate(db, model, runner, reviewer_tests):
    spec = make_pending_plan_spec(db)
    model.script("planner", Reply(planner_reply()))
    model.script("architect", Reply(architect_reply()))
    model.script("design_review", Reply(design_review_reply("PASS")))
    model.script("implementer", Reply(implementer_reply()))
    model.script("reviewer", Reply(reviewer_reply("PASS", tests=reviewer_tests)))
    out = drive(db, spec.id, model, approve_all, runner=runner)
    gate = [g for g in out.gates if g.gate_type == GateType.RELEASE_APPROVAL][-1]
    return gate, db.gate_basis(gate.id)


@pytest.mark.parametrize("reviewer_tests", [
    {"tests/test_seam.py": TEST_FILE},                     # a file of its own
    {TEST_PATH: TEST_FILE},                                # the implementer's, byte for byte
    {TEST_PATH: TEST_FILE, "tests/test_seam.py": TEST_FILE},
])
def test_a_reviewer_that_changed_nothing_leaves_no_caveat(db, model, runner, reviewer_tests):
    gate, basis = _release_gate(db, model, runner, reviewer_tests)
    assert basis == {"kind": "tests_and_review_passed", "caveats": []}
    # A copy of what was there is kept in the event and not shown: a warning
    # on nearly every gate stops being read (DEV-1119).
    assert "REDIRECTED OR REFUSED" not in gate.prompt_md
    refused = [r for e in db.list_events_by_kind(spec_id=gate.spec_id, kind=EventKind.AGENT_RAN)
               for r in (e.payload.get("refused") or [])]
    assert bool(refused) == (TEST_PATH in reviewer_tests)


def test_a_reviewer_version_that_differs_is_a_caveat(db, model, runner):
    gate, basis = _release_gate(
        db, model, runner, {TEST_PATH: TEST_FILE + "\n# a stricter case\n"})
    assert basis["caveats"] == ["reviewer writes redirected or refused"]
    assert "REDIRECTED OR REFUSED" in gate.prompt_md
