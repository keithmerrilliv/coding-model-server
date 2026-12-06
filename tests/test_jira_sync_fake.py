"""JiraSync forward/reverse behavior against FakeJiraClient (DEV-129).

The sync worker is the bridge between the SQLite source of truth and the
human acting in Jira; it previously had zero tests. These drive tick()
directly (no thread) and pin: forward mirroring of specs and gates,
watermark idempotency, and reverse application of human decisions.
"""
import pytest

from coding_model_autonomous.jira_client import (
    FakeJiraClient,
    STATUS_CANCELLED,
    STATUS_DONE,
    STATUS_IN_REVIEW,
    STATUS_REJECTED,
)
from coding_model_autonomous.jira_sync import JiraSync
from coding_model_autonomous.models import GateStatus, GateType, SpecStatus


@pytest.fixture
def sync(db):
    return JiraSync(db, FakeJiraClient())


@pytest.fixture
def spec_and_gate(db):
    spec = db.create_spec(title="demo spec", source_md_path="spec.md")
    (db.spec_dir(spec.id) / "spec.md").write_text("# demo spec\ndo the thing")
    db.update_spec_status(spec.id, SpecStatus.EXECUTING)
    gate = db.create_gate(spec_id=spec.id, gate_type=GateType.RELEASE_APPROVAL,
                          prompt_md="## approve release?")
    return spec, gate


def test_forward_mirrors_spec_and_gate(db, sync, spec_and_gate):
    spec, gate = spec_and_gate
    sync.tick()

    spec = db.get_spec(spec.id)
    gate = db.get_gate(gate.id)
    assert spec.jira_epic_key is not None
    assert gate.jira_issue_key is not None
    issue = sync.client.get_issue(gate.jira_issue_key)
    assert issue.parent_key == spec.jira_epic_key
    # Gate issues land in "In Review" so the human knows it's on them.
    assert issue.status == STATUS_IN_REVIEW


def test_forward_is_idempotent_across_ticks(db, sync, spec_and_gate):
    sync.tick()
    creates = [c for c in sync.client.call_log
               if c[0] in ("create_epic", "create_issue")]
    sync.tick()
    creates_after = [c for c in sync.client.call_log
                     if c[0] in ("create_epic", "create_issue")]
    assert creates_after == creates  # watermark advanced; nothing re-mirrored


def test_reverse_applies_human_approval_with_comment_as_notes(
        db, sync, spec_and_gate):
    spec, gate = spec_and_gate
    sync.tick()
    issue_key = db.get_gate(gate.id).jira_issue_key

    # Human approves in the Jira UI: comment + move to Done.
    sync.client.add_comment(issue_key, "ship it")
    sync.client.transition_issue(issue_key, STATUS_DONE)
    sync.tick()

    gate = db.get_gate(gate.id)
    assert gate.status is GateStatus.APPROVED
    assert gate.reviewer_notes == "ship it"


def test_reverse_applies_human_rejection(db, sync, spec_and_gate):
    spec, gate = spec_and_gate
    sync.tick()
    issue_key = db.get_gate(gate.id).jira_issue_key

    sync.client.transition_issue(issue_key, STATUS_REJECTED)
    sync.tick()

    assert db.get_gate(gate.id).status is GateStatus.REJECTED


def test_reverse_leaves_untouched_issue_pending(db, sync, spec_and_gate):
    spec, gate = spec_and_gate
    sync.tick()
    sync.tick()  # human hasn't acted; nothing may change
    assert db.get_gate(gate.id).status is GateStatus.PENDING


# ── DEV-149: rejecting from a stock workflow (no "Rejected" status) ──────────

def test_done_with_reject_comment_is_a_rejection(db, sync, spec_and_gate):
    # Stock Jira Cloud workflows only reach Done — which used to read back
    # as approval no matter what the human meant. The REJECT comment token
    # flips it, and the comment (reasons included) becomes the notes.
    spec, gate = spec_and_gate
    sync.tick()
    issue_key = db.get_gate(gate.id).jira_issue_key

    sync.client.add_comment(issue_key, "REJECT — wrong approach, use the v2 API")
    sync.client.transition_issue(issue_key, STATUS_DONE)
    sync.tick()

    gate = db.get_gate(gate.id)
    assert gate.status is GateStatus.REJECTED
    assert "v2 API" in gate.reviewer_notes


def test_rejected_casing_variant_also_counts(db, sync, spec_and_gate):
    spec, gate = spec_and_gate
    sync.tick()
    issue_key = db.get_gate(gate.id).jira_issue_key

    sync.client.add_comment(issue_key, "rejected: tests are missing")
    sync.client.transition_issue(issue_key, STATUS_DONE)
    sync.tick()

    assert db.get_gate(gate.id).status is GateStatus.REJECTED


def test_plain_done_with_normal_comment_still_approves(db, sync, spec_and_gate):
    # A comment that merely CONTAINS the word reject mid-sentence must not
    # flip an approval — only a comment that STARTS with the token does.
    spec, gate = spec_and_gate
    sync.tick()
    issue_key = db.get_gate(gate.id).jira_issue_key

    sync.client.add_comment(issue_key, "I almost decided to reject, but ship it")
    sync.client.transition_issue(issue_key, STATUS_DONE)
    sync.tick()

    assert db.get_gate(gate.id).status is GateStatus.APPROVED


def _on(sync, issue_key, method):
    return [c[1] for c in sync.client.call_log
            if c[0] == method and c[1]["key"] == issue_key]


def test_consuming_an_approved_gate_moves_its_issue_once(db, sync, spec_and_gate):
    # The daemon consumes a decided gate with cancel_gate, which writes its
    # own gate_responded event. Both events are mirrored in one pass here,
    # after the consumption, so a handler reading the live status would see
    # "cancelled" for both.
    spec, gate = spec_and_gate
    sync.tick()
    issue_key = db.get_gate(gate.id).jira_issue_key
    sync.client.call_log.clear()

    db.respond_to_gate(gate.id, "approved", notes="ship it",
                       responded_by=("human", "keith"))
    db.cancel_gate(gate.id)
    sync.tick()

    assert [c["target_status"] for c in _on(sync, issue_key, "transition_issue")] \
        == [STATUS_DONE]
    assert len(_on(sync, issue_key, "add_comment")) == 1
    assert sync.client.get_issue(issue_key).status == STATUS_DONE


def test_a_pending_gate_retired_with_its_spec_is_cancelled_in_jira(
        db, sync, spec_and_gate):
    spec, gate = spec_and_gate
    sync.tick()
    issue_key = db.get_gate(gate.id).jira_issue_key

    db.cancel_gate(gate.id)   # what retire_open_gates does on a terminal spec
    sync.tick()

    assert sync.client.get_issue(issue_key).status == STATUS_CANCELLED


def test_a_born_cancelled_gate_is_not_mirrored(db, sync):
    spec = db.create_spec(title="gone", source_md_path="spec.md")
    (db.spec_dir(spec.id) / "spec.md").write_text("# gone")
    db.update_spec_status(spec.id, SpecStatus.CANCELLED)
    gate = db.create_gate(spec_id=spec.id, gate_type=GateType.RELEASE_APPROVAL,
                          prompt_md="late pass")
    assert gate.status is GateStatus.CANCELLED

    sync.tick()

    assert db.get_gate(gate.id).jira_issue_key is None
    assert not [c for c in sync.client.call_log if c[0] == "create_issue"]


def test_a_failed_gate_transition_is_retried_not_lost(db, sync, spec_and_gate):
    spec, gate = spec_and_gate
    sync.tick()
    issue_key = db.get_gate(gate.id).jira_issue_key
    db.respond_to_gate(gate.id, "rejected", notes="no",
                       responded_by=("human", "keith"))

    real = sync.client.transition_issue
    failures = {"n": 1}

    def flaky(key, target):
        if failures["n"]:
            failures["n"] -= 1
            raise RuntimeError("jira down")
        return real(key, target)

    sync.client.transition_issue = flaky
    sync._forward_sync()
    assert sync.client.get_issue(issue_key).status != STATUS_REJECTED

    sync._forward_sync()
    assert sync.client.get_issue(issue_key).status == STATUS_REJECTED
    assert len(_on(sync, issue_key, "add_comment")) == 1
