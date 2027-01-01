"""Delivery: pushing a completed spec's tested files to the target repo, and retrying owed deliveries.

Moved out of orchestrator_daemon.py (DEV-1007).
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING
import json
import weakref
from coding_model_autonomous import (
    ArtifactKind,
    Database,
    EventKind,
    SpecStatus,
)
from coding_model_autonomous.models import Spec
from coding_model_autonomous import (
    delivery, settings,
)
from coding_model_server.daemon import common
from coding_model_server.daemon import core
from coding_model_server.daemon import reviewer_tests
from coding_model_autonomous.workspace import (
    ArtifactLedger,
)

if TYPE_CHECKING:   # annotation only: the scheduler sits above this layer
    from coding_model_server.orchestrator_daemon import SpecScheduler

logger = logging.getLogger("orchestrator")


def _deliver_completed_spec(db: Database, spec: Spec) -> None:
    """Push a DONE spec's code artifacts to a pipeline branch (DEV-535).

    Every outcome — pushed, skipped, failed — is written to
    delivery_report.md and recorded as an AGENT_RAN event with
    `model_call: False` (the anomaly-record convention), so an operator can
    always answer "did the change actually leave the workspace?" from the
    run itself. The old failure mode was silence.
    """
    spec_dir = db.spec_dir(spec.id)
    strategy = core._load_plan(spec).get("test_strategy")
    if not isinstance(strategy, dict):
        strategy = {}
    code_paths = [a.path for a in
                  db.list_artifacts(spec.id, kind=ArtifactKind.CODE)]
    added = reviewer_tests.recorded(db, spec.id)
    result = delivery.deliver_spec(
        spec.id, spec.title, spec_dir, code_paths,
        repo_name=strategy.get("repo"),
        protected_paths=strategy.get("protected_paths") or [],
        tested_hashes=_recorded_artifact_hashes(db, spec.id),
        extra_tests=added.delivered,
        # DEV-1050: the pre-gate check runs whenever the plan names a
        # framework, so for such a plan a missing record is a refusal.
        build_check_required=str(strategy.get("framework") or "") or None,
    )
    for path, why in result.left_out.items():
        added.leave(path, why)
    _record_delivery_outcome(db, spec, result, code_paths,
                             added.markdown() if result.status == "pushed" else "")


def _record_delivery_outcome(db: Database, spec: Spec,
                             result: "delivery.DeliveryResult",
                             code_paths: "list[str]", more: str = "") -> None:
    """Write a delivery's outcome where an operator looks for it: the log,
    delivery_report.md, and the `delivery` event — which is also what settles
    the debt (see delivery.delivery_debt), so every path that ends a delivery
    ends here."""
    log = logger.info if result.status == "pushed" else logger.warning
    log("spec %s: delivery %s — %s", spec.id, result.status, result.detail)
    try:
        ledger = ArtifactLedger.open(db, spec, db.spec_dir(spec.id))
        sizes = ledger.size_block(code_paths,
                                  "Delivered files vs the repository version")
        ledger.note("delivery_report.md",
                    f"# Delivery — {result.status}\n\n{result.detail}\n{sizes}{more}")
    except OSError as e:
        logger.warning("spec %s: could not write delivery_report.md: %s",
                       spec.id, e)
    common._anomaly(db, spec, None, delivery.OUTCOME_ROLE, status=result.status,
             branch=result.branch, detail=result.detail[:500])


def _attempt_delivery(db: Database, spec: Spec) -> None:
    """Start one delivery of a DONE spec and see it to a recorded outcome.

    The attempt is recorded before anything slow happens, so a process that
    dies mid-push leaves an attempt with no outcome — which is how the next
    start knows to try again, and how many times it already has. At the cap
    the interruption itself becomes the outcome: something about this
    delivery keeps outliving the daemon, and the operator is told instead of
    the daemon trying on every start forever.

    An exception is an outcome too (failed, with the exception as the
    report), not an interruption: retrying a deterministic crash is the loop
    the cap exists to prevent, and the operator can redeliver once it is
    understood.
    """
    cap = settings.DELIVERY_MAX_ATTEMPTS
    attempts = delivery.delivery_debt(db, spec.id).attempts
    if attempts >= cap:
        _record_delivery_outcome(db, spec, delivery.DeliveryResult(
            "failed",
            f"delivery was started {attempts} time(s) and interrupted each "
            f"time before reaching an outcome "
            f"(AUTONOMOUS_DELIVERY_MAX_ATTEMPTS={cap}) — not retried again. "
            f"The artifacts remain in "
            f"{db.spec_dir(spec.id)}; once the cause is understood, run "
            f"`coding-model-autonomous redeliver {spec.id}`."), [])
        return
    common._anomaly(db, spec, None, delivery.ATTEMPT_ROLE, attempt=attempts + 1,
             max_attempts=cap)
    try:
        _deliver_completed_spec(db, spec)
    except Exception as exc:
        logger.exception("spec %s: delivery step crashed", spec.id)
        _record_delivery_outcome(db, spec, delivery.DeliveryResult(
            "failed",
            f"delivery step crashed: {type(exc).__name__}: {exc}. The "
            f"artifacts remain in {db.spec_dir(spec.id)}; run "
            f"`coding-model-autonomous redeliver {spec.id}` to try again."), [])


class _DeliveryWatch:
    """Which specs might owe a delivery, as far as one Database's events have
    been read. Tick-thread only, like the scheduler."""

    def __init__(self) -> None:
        self.cursor: "int | None" = None      # last event id examined
        self.pending: set[str] = set()


# Keyed by Database so the bookkeeping dies with it and two databases in one
# process (the test suite) never read each other's cursor.
_delivery_watches: "weakref.WeakKeyDictionary[Database, _DeliveryWatch]" = (
    weakref.WeakKeyDictionary())


_EVENT_BATCH = 500


def _deliver_owed(db: Database, scheduler: "SpecScheduler | None" = None) -> None:
    """Deliver every DONE spec whose delivery is owed (see delivery.py).

    Two things leave a debt nothing else would collect: a restart that cut a
    delivery off, and an operator's `redeliver`, which the API server records
    in the database for this process to act on.

    Finding them must cost nothing on an ordinary tick, so the DONE specs are
    scanned once per process — the interrupted ones can only predate it — and
    after that only events newer than the cursor are read. A candidate is
    just a spec worth asking about: _run_owed_delivery asks the events again
    before doing anything. With a scheduler the delivery goes through it
    under the spec's id, so it can never overlap the pass that is delivering
    the same spec right now; a refused submit simply stays pending.
    """
    watch = _delivery_watches.setdefault(db, _DeliveryWatch())
    if watch.cursor is None:
        newest = db.list_recent_events(limit=1)
        watch.cursor = (newest[0].id or 0) if newest else 0
        # list_specs' default window (the 100 newest): an interrupted
        # delivery belongs to a spec that had only just finished.
        for spec in db.list_specs(status=SpecStatus.DONE):
            if delivery.delivery_debt(db, spec.id).owed:
                watch.pending.add(spec.id)
    else:
        cursor: int = watch.cursor
        while True:
            batch = db.events_after(cursor, limit=_EVENT_BATCH)
            for ev in batch:
                if ev.id is not None:
                    cursor = watch.cursor = ev.id
                if (ev.kind == EventKind.AGENT_RAN and ev.spec_id
                        and (ev.payload or {}).get("role") in (
                            delivery.REQUESTED_ROLE, delivery.ATTEMPT_ROLE)):
                    watch.pending.add(ev.spec_id)
            if len(batch) < _EVENT_BATCH:
                break
    for spec_id in sorted(watch.pending):
        if scheduler is None:
            watch.pending.discard(spec_id)
            _run_owed_delivery(db, spec_id)
        elif scheduler.submit(spec_id, "delivery", _run_owed_delivery,
                              db, spec_id):
            watch.pending.discard(spec_id)


def _run_owed_delivery(db: Database, spec_id: str) -> None:
    """Deliver *spec_id* if it is DONE and still owes a delivery. Never
    raises: this runs beside the state machine, not in it."""
    try:
        spec = db.get_spec(spec_id)
        if spec is None or spec.status != SpecStatus.DONE:
            return
        if not delivery.delivery_debt(db, spec_id).owed:
            return
        logger.warning("spec %s: delivery is owed with no recorded outcome "
                       "(interrupted, or redelivery requested) — delivering",
                       spec_id)
        _attempt_delivery(db, spec)
    except Exception:
        logger.exception("spec %s: owed delivery crashed (spec stays DONE; "
                         "artifacts remain in the workspace)", spec_id)


# TEST_RAN phases that record what a passing run verified: an attempt's
# pre-gate build check, and a passing synthesis, which replaces the
# workspace every earlier check saw.
_TESTED_MANIFEST_PHASES = ("pre_gate_build_check", "synthesis")


def _recorded_artifact_hashes(db: Database, spec_id: str) -> "dict | None":
    """What the spec's most recent passing build check or synthesis verified
    (path → sha256), read from that run's event; None when none recorded one.

    The same map is written to tested_manifest.json in the workspace, but the
    workspace is writable by the code the check runs and the events table is
    not, so this is the copy delivery compares against. A read error
    propagates: delivering unverified because the record could not be read
    would be the silent pass this record exists to prevent.
    """
    for ev in db.list_events_by_kind(spec_id=spec_id, kind=EventKind.TEST_RAN,
                                     limit=-1):
        try:
            payload = json.loads(ev.payload_json or "{}")
        except (TypeError, ValueError):
            continue
        if (isinstance(payload, dict)
                and payload.get("phase") in _TESTED_MANIFEST_PHASES
                and isinstance(payload.get("artifact_hashes"), dict)):
            return payload["artifact_hashes"]
    return None
