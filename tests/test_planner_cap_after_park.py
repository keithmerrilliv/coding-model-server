"""An approved planner park restarts the planner's no-verdict count (DEV-1005).

The planner parks behind an infrastructure gate after `cap` consecutive
no-verdicts. Approving the gate puts the spec back in PENDING_PLAN, but the
count used to run over every planner no-verdict the spec ever had, so the
first transient failure after the approval parked it again at once. The
newest planner park record now ends the count, as it does for an
implementer attempt (DEV-1004, BUG-6).
"""
import json

import pytest

from coding_model_server.daemon import planning
from coding_model_autonomous.models import EventKind, GateType, SpecStatus
from coding_model_autonomous.outcome import Failure, FailureClass


def _planner_failure(detail="empty completion"):
    return Failure(FailureClass.EMPTY_COMPLETION, "planner", "model_call",
                   detail, phase="planner")


def _classified(db, spec_id):
    return [json.loads(e.payload_json)
            for e in db.list_events_by_kind(spec_id=spec_id,
                                            kind=EventKind.FAILURE_CLASSIFIED,
                                            limit=-1)]


@pytest.fixture
def spec(db):
    s = db.create_spec(title="demo", source_md_path="spec.md")
    return db.get_spec(s.id)


def _park(db, spec):
    cap = _planner_failure().cap
    for _ in range(cap + 1):
        planning._planner_no_verdict(db, spec, _planner_failure("model down"))
    assert _classified(db, spec.id)[0]["disposition"] == "park"
    [gate] = db.list_gates_for_spec(spec.id, GateType.CLARIFICATION)
    db.respond_to_gate(gate.id, "approved", notes="server is back",
                       responded_by=("human", "test"))
    db.update_spec_status(spec.id, SpecStatus.PENDING_PLAN)
    return cap


def test_one_failure_after_an_approved_park_requeues(db, spec):
    _park(db, spec)
    planning._planner_no_verdict(db, spec, _planner_failure("one more blip"))
    newest = _classified(db, spec.id)[0]
    assert newest["disposition"] == "requeue"
    assert newest["consecutive"] == 1
    assert db.get_spec(spec.id).status is SpecStatus.PENDING_PLAN
    assert len(db.list_gates_for_spec(spec.id, GateType.CLARIFICATION)) == 1


def test_the_cap_still_binds_after_an_approved_park(db, spec):
    cap = _park(db, spec)
    for _ in range(cap):
        planning._planner_no_verdict(db, spec, _planner_failure())
    assert _classified(db, spec.id)[0]["disposition"] == "requeue"
    planning._planner_no_verdict(db, spec, _planner_failure("down again"))
    newest = _classified(db, spec.id)[0]
    assert newest["disposition"] == "park"
    assert newest["consecutive"] == cap + 1
    assert len(db.list_gates_for_spec(spec.id, GateType.CLARIFICATION)) == 2


def test_other_phases_park_records_do_not_reset_the_planner_count(db, spec):
    db.record_event(EventKind.FAILURE_CLASSIFIED, spec_id=spec.id,
                    payload={"phase": "implementer", "disposition": "park",
                             "outcome": "no_verdict"})
    planning._planner_no_verdict(db, spec, _planner_failure())
    planning._planner_no_verdict(db, spec, _planner_failure())
    assert _classified(db, spec.id)[0]["consecutive"] == 2
