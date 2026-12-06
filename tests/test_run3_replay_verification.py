"""Replay run 3's real artifacts through the new paths — DEV-468 / DEV-469.

These do not use fixtures. They read the actual failure output that
spec_cc7dd609 produced on 2026-08-03 and assert the new logic fires on it.
That matters because the first cut of DEV-468 keyed on whole-signature
equality and, verified against this same data, would never have fired: no two
consecutive attempts had identical error *sets*, even though the design-caused
diagnostics persisted through four of the five.

Skipped rather than failed when the artifacts are gone, so the suite still
passes on a machine without that run's workspace.
"""
import pathlib

import pytest

from coding_model_server.daemon import implementer_stage
from coding_model_server.daemon import synthesis_stage
from coding_model_server.daemon import reviewer_stage
from coding_model_server.daemon import build_feedback
from coding_model_autonomous import outcome as _outcome
from coding_model_autonomous.models import SpecStatus, TaskStatus
from coding_model_autonomous import diagnostics

RUN3 = pathlib.Path("var/tasks_db/specs/spec_cc7dd609")
RETRIES = RUN3 / "retry_history"

pytestmark = pytest.mark.skipif(
    not RETRIES.is_dir(), reason="run 3 artifacts not present on this machine")


def _reject(db, spec_id, notes):
    """A build-failure verdict charged to the implementer, as dispose records
    it (DEV-631: the routing signal reads the failure stream, not gates)."""
    impls = db.list_tasks_for_spec_by_role(spec_id, "implementer")
    task = impls[0] if impls else db.create_task(
        spec_id=spec_id, agent="implementer", role="implementer", title="build")
    first = notes.strip().splitlines()[0] if notes.strip() else ""
    _outcome._record(db, db.get_spec(spec_id), task, _outcome.Failure(
        _outcome.FailureClass.BUILD_FAILURE, "implementer", "build_check",
        first, feedback=notes), "charge", 0)


def _build_failures():
    """(name, text) for each retry that recorded a build failure, in order."""
    out = []
    for r in sorted(RETRIES.glob("retry_*"),
                    key=lambda p: int(p.name.split("_")[1])):
        f = r / "build_failure.txt"
        if f.is_file():
            out.append((r.name, f.read_text()))
    return out


# ── DEV-468: the design-caused diagnostics must be detectable ────────────────

def test_run3_had_no_two_consecutive_identical_signatures():
    """Pins why the first implementation was inert — this is the regression."""
    sigs = [build_feedback._diagnostic_messages(t) for _, t in _build_failures()]
    assert len(sigs) >= 2
    assert all(a != b for a, b in zip(sigs, sigs[1:])), (
        "if this ever becomes false, whole-signature equality would work and "
        "this test is no longer pinning anything")


def test_design_caused_diagnostics_persist_across_run3():
    """The signal the fix actually keys on."""
    msg_sets = [build_feedback._diagnostic_messages(t) for _, t in _build_failures()]
    mutating = "'mutating' is not valid on instance methods in classes"
    seen = sum(1 for s in msg_sets if mutating in s)
    assert seen >= 4, f"expected the design's `mutating` defect throughout, saw {seen}"


def test_consecutive_pairs_share_a_persistent_diagnostic(db):
    """Every adjacent pair in run 3 shares at least one surviving diagnostic,
    so the router would have had a signal at each step."""
    failures = _build_failures()
    spec = db.create_spec(title="r3", source_md_path="spec.md")
    fired = 0
    for i, (name, text) in enumerate(failures):
        if i:
            persistent = build_feedback._persistent_diagnostics(db, spec.id, text, lookback=1)
            if persistent:
                fired += 1
        _reject(db, spec.id, text)
    assert fired >= 3, f"router would have fired on only {fired} of 4 transitions"


def test_router_fires_on_run3s_second_failure(db):
    """End to end: replay attempt 1 then attempt 2, assert we go upstream."""
    failures = _build_failures()
    spec = db.create_spec(title="r3", source_md_path="spec.md")
    db.update_spec_status(spec.id, SpecStatus.EXECUTING)
    arch = db.create_task(spec_id=spec.id, agent="architect", role="architect",
                          title="design")
    impl = db.create_task(spec_id=spec.id, agent="implementer",
                          role="implementer", title="build")
    spec_dir = db.spec_dir(spec.id)
    spec_dir.mkdir(parents=True, exist_ok=True)

    # attempt 1 recorded exactly as the build-failure path records it
    _reject(db, spec.id, failures[0][1])

    # attempt 2 arrives; pick the next one sharing a diagnostic with attempt 1
    shared = None
    for _, text in failures[1:]:
        if build_feedback._diagnostic_messages(text) & build_feedback._diagnostic_messages(failures[0][1]):
            shared = text
            break
    assert shared is not None, "run 3 had no adjacent overlap to replay"

    routed = implementer_stage._route_build_failure_to_architect(
        db, db.get_spec(spec.id), db.get_task(impl.id), spec_dir,
        shared, "first diagnostic")
    assert routed is True
    assert db.get_task(arch.id).status is TaskStatus.PENDING
    assert db.get_task(arch.id).retry_count == 1
    assert db.get_task(impl.id).retry_count == 0  # not charged

    fb = (spec_dir / "design_review_feedback.md").read_text()
    assert "cannot be built as written" in fb
    assert "survived" in fb


def test_a_genuinely_new_failure_does_not_route(db):
    """Progress must still look like progress."""
    spec = db.create_spec(title="r3", source_md_path="spec.md")
    db.update_spec_status(spec.id, SpecStatus.EXECUTING)
    db.create_task(spec_id=spec.id, agent="architect", role="architect", title="d")
    impl = db.create_task(spec_id=spec.id, agent="implementer",
                          role="implementer", title="b")
    spec_dir = db.spec_dir(spec.id)
    spec_dir.mkdir(parents=True, exist_ok=True)
    _reject(db, spec.id, _build_failures()[0][1])

    assert implementer_stage._route_build_failure_to_architect(
        db, db.get_spec(spec.id), db.get_task(impl.id), spec_dir,
        "X.swift:1:1: error: something entirely new and unrelated",
        "new") is False


# ── DEV-469: the real synthesis failure must be repair-eligible ──────────────

def test_run3_synthesis_output_is_recognised_as_a_build_failure():
    out = RUN3 / "test_output.txt"
    if not out.is_file():
        pytest.skip("synthesis output not present")
    text = out.read_text()
    reason = reviewer_stage._detect_build_failure(text, "swift_test", False)
    assert reason is not None, "the real synthesis failure must be repair-eligible"
    assert diagnostics.pass_rate(text) is None, "no runner summary — the old gate"
    # the two type errors that ended run 3
    assert "Int64" in text


# ── driver noise must never look like a persistent defect ────────────────────

def test_driver_noise_is_not_counted_as_a_diagnostic():
    """`error: fatalError` and `error: emit-module command failed` appear in
    nearly every failed Swift build regardless of cause — 5 of 5 in run 3. When
    they counted, every pair of consecutive failures looked like the same
    unfixable defect and a good design was sent back for revision on no
    evidence (observed live on run 4, 01:29)."""
    noise = ("Building for debugging...\n"
             "error: fatalError\n"
             "error: emit-module command failed with exit code 1 "
             "(use -v to see invocation)\n")
    assert build_feedback._diagnostic_messages(noise) == set()
    assert synthesis_stage._attributed_diagnostics(noise) == []


def test_two_failures_sharing_only_driver_noise_do_not_route(db):
    spec = db.create_spec(title="noise", source_md_path="spec.md")
    db.update_spec_status(spec.id, SpecStatus.EXECUTING)
    arch = db.create_task(spec_id=spec.id, agent="architect", role="architect",
                          title="d")
    impl = db.create_task(spec_id=spec.id, agent="implementer",
                          role="implementer", title="b")
    spec_dir = db.spec_dir(spec.id)
    spec_dir.mkdir(parents=True, exist_ok=True)

    first = ("A.swift:1:1: error: alpha only here\nerror: fatalError\n")
    second = ("B.swift:9:9: error: beta only here\nerror: fatalError\n")
    _reject(db, spec.id, first)

    assert implementer_stage._route_build_failure_to_architect(
        db, db.get_spec(spec.id), db.get_task(impl.id), spec_dir,
        second, "beta") is False
    # a fresh task is already PENDING, so retry_count is the meaningful signal
    assert db.get_task(arch.id).retry_count == 0
    assert not (spec_dir / "design_review_feedback.md").exists()


def test_run3_pairs_share_a_located_diagnostic_after_filtering():
    """The real signal survives the filter — all four transitions."""
    sets = [build_feedback._diagnostic_messages(t) for _, t in _build_failures()]
    shared = [a & b for a, b in zip(sets, sets[1:])]
    assert all(s for s in shared), "every adjacent pair must still share one"
    assert all("fatalError" not in s for s in sets)
