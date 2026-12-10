"""Autonomous-mode HTTP routes: spec ingest, task store, review gates.

State lives in var/tasks_db/tasks.sqlite via coding_model_autonomous.Database. The
orchestrator daemon (coding-model-orchestrator.service) reads/writes the same database
to drive planning and gate processing — these endpoints are the public HTTP face
of that store. The Database singleton is obtained from runtime.get_autonomous_db.
"""
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from coding_model_server.runtime import get_autonomous_db, verify_admin_key
from coding_model_autonomous import delivery, gate_policy
from coding_model_autonomous.db import GateAlreadyDecidedError, SpecAlreadyTerminal
from coding_model_autonomous.models import SpecStatus
from coding_model_autonomous.models import (
    CALLER_RESPONDER_KINDS,
    CancelSpecRequest,
    GateRespondRequest,
    RaiseTierRequest,
    SpecSummary,
    SubmitSpecRequest,
    SubmitSpecResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter()


def _extract_title_from_md(markdown: str) -> str:
    """Pull the first H1 ('# Title') out of a markdown document."""
    for line in markdown.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip() or "untitled spec"
    return "untitled spec"


@router.post("/v1/autonomous/specs", dependencies=[Depends(verify_admin_key)])
def submit_spec(request: SubmitSpecRequest) -> SubmitSpecResponse:
    """Accept a markdown spec, persist it on disk, and create a Spec record.

    The orchestrator daemon polls for new specs and runs the planner agent
    against them. This endpoint returns immediately — execution is async.
    """
    if not request.markdown.strip():
        raise HTTPException(status_code=400, detail="markdown is empty")

    MAX_SPEC_BYTES = 256 * 1024  # 256 KB cap on a single spec
    if len(request.markdown.encode("utf-8")) > MAX_SPEC_BYTES:
        raise HTTPException(status_code=413, detail="spec exceeds 256 KB")

    title = (request.title.strip() if request.title
             else _extract_title_from_md(request.markdown))

    db = get_autonomous_db()
    # The markdown lands in the spec's workspace directory before the row is
    # committed (see create_spec). source_md_path is relative to that
    # directory so other components don't need to know the workspace root.
    spec = db.create_spec(title=title, source_md_path="spec.md",
                          markdown=request.markdown)

    logger.info("Autonomous spec submitted: %s (%s, %d bytes)",
                spec.id, title, len(request.markdown))
    return SubmitSpecResponse(spec_id=spec.id, title=spec.title, status=spec.status)


@router.get("/v1/autonomous/specs", dependencies=[Depends(verify_admin_key)])
def list_autonomous_specs(limit: int = 50) -> list[dict]:
    """List recent specs (newest first), no events or gates."""
    db = get_autonomous_db()
    specs = db.list_specs(limit=limit)
    return [s.model_dump(mode="json") for s in specs]


@router.get("/v1/autonomous/specs/{spec_id}", dependencies=[Depends(verify_admin_key)])
def get_autonomous_spec(spec_id: str) -> SpecSummary:
    """Full status for a single spec including open gates and recent events."""
    db = get_autonomous_db()
    spec = db.get_spec(spec_id)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"spec {spec_id} not found")
    return SpecSummary(
        spec=spec,
        open_gates=db.list_open_gates(spec_id=spec_id),
        task_count=db.count_tasks_for_spec(spec_id),
        recent_events=db.list_recent_events(spec_id=spec_id, limit=20),
        tasks=db.list_tasks_for_spec(spec_id),
        all_gates=db.list_gates_for_spec(spec_id),
    )


@router.post("/v1/autonomous/specs/{spec_id}/cancel",
             dependencies=[Depends(verify_admin_key)])
def cancel_spec(spec_id: str, request: Optional[CancelSpecRequest] = None) -> dict:
    """Cancel a running spec (DEV-583, DEV-493): CANCELLED survives any pass
    still in flight (DEV-567), open gates are cancelled, task rows closed,
    the reason recorded. A model call already issued runs to completion and
    is discarded; a leaked slot is reaped by the model server (DEV-582)."""
    db = get_autonomous_db()
    reason = request.reason if request else None
    try:
        summary = db.cancel_spec(spec_id, reason=reason, by="operator")
    except ValueError:
        raise HTTPException(status_code=404, detail=f"spec {spec_id} not found")
    except SpecAlreadyTerminal as e:
        raise HTTPException(status_code=409, detail=str(e))
    logger.warning("Spec %s cancelled by operator: %s", spec_id, reason or "no reason")
    return summary


@router.get("/v1/autonomous/specs/{spec_id}/tier",
            dependencies=[Depends(verify_admin_key)])
def get_spec_tier(spec_id: str) -> dict:
    """The spec's consequence tier (DEV-980): the highest assigned, with its
    reasons, and the floor the pipeline computed. ``tier`` is null for a spec
    planned before tiers existed."""
    db = get_autonomous_db()
    if db.get_spec(spec_id) is None:
        raise HTTPException(status_code=404, detail=f"spec {spec_id} not found")
    tier = gate_policy.effective_tier(db, spec_id)
    return {"spec_id": spec_id, "tier": tier.tier if tier else None,
            "reasons": list(tier.reasons) if tier else [],
            "computed": gate_policy.computed_tier(db, spec_id)}


@router.post("/v1/autonomous/specs/{spec_id}/tier",
             dependencies=[Depends(verify_admin_key)])
def raise_spec_tier(spec_id: str, request: RaiseTierRequest) -> dict:
    """Raise a spec's consequence tier (DEV-980). A tier is never lowered: a
    request below the current one is refused with 409."""
    by = request.responded_by
    if by.kind not in CALLER_RESPONDER_KINDS:
        raise HTTPException(
            status_code=400,
            detail=f"responded_by.kind must be one of {list(CALLER_RESPONDER_KINDS)}")
    db = get_autonomous_db()
    if db.get_spec(spec_id) is None:
        raise HTTPException(status_code=404, detail=f"spec {spec_id} not found")
    try:
        try:
            policy = gate_policy.load_policy()
        except gate_policy.PolicyError:
            policy = None  # the tier is still recorded, without a policy version
        tier = gate_policy.raise_tier(db, spec_id, request.tier, (by.kind, by.name),
                                      request.reason or "", policy=policy)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    logger.info("Spec %s tier set to %s by %s:%s", spec_id, tier.tier, by.kind, by.name)
    return {"spec_id": spec_id, "tier": tier.tier, "reasons": list(tier.reasons)}


@router.post("/v1/autonomous/specs/{spec_id}/redeliver",
             dependencies=[Depends(verify_admin_key)])
def redeliver_spec(spec_id: str) -> dict:
    """Ask for a DONE spec's artifacts to be delivered again.

    Delivery needs the orchestrator's environment (its remotes, its deploy
    key), so this process does not run it: it records that delivery is owed
    and the daemon delivers on its next tick, writing the outcome to the
    spec's events and delivery_report.md as it does for any delivery.
    ``queued`` is False when a delivery was already owed — the request is
    then already being served and is not doubled.
    """
    db = get_autonomous_db()
    spec = db.get_spec(spec_id)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"spec {spec_id} not found")
    if spec.status != SpecStatus.DONE:
        raise HTTPException(
            status_code=409,
            detail=(f"spec {spec_id} is {spec.status.value}; only a DONE spec "
                    f"has approved artifacts to deliver"))
    queued = delivery.request_delivery(db, spec_id, "operator")
    logger.info("Spec %s: redelivery %s by operator", spec_id,
                "requested" if queued else "already owed when requested")
    return {"spec_id": spec_id, "queued": queued}


@router.get("/v1/autonomous/gates", dependencies=[Depends(verify_admin_key)])
def list_open_gates(spec_id: Optional[str] = None) -> list[dict]:
    """List all open review gates, optionally filtered by spec."""
    db = get_autonomous_db()
    gates = db.list_open_gates(spec_id=spec_id)
    return [g.model_dump(mode="json") for g in gates]


@router.get("/v1/autonomous/gates/{gate_id}", dependencies=[Depends(verify_admin_key)])
def get_gate(gate_id: str) -> dict:
    db = get_autonomous_db()
    gate = db.get_gate(gate_id)
    if gate is None:
        raise HTTPException(status_code=404, detail=f"gate {gate_id} not found")
    return gate.model_dump(mode="json")


@router.post("/v1/autonomous/gates/{gate_id}/respond",
             dependencies=[Depends(verify_admin_key)])
def respond_to_gate(gate_id: str, request: GateRespondRequest) -> dict:
    """Approve or reject a review gate. The orchestrator daemon picks up the
    state change on its next tick and proceeds (or rolls back).
    """
    if request.decision not in ("approved", "rejected"):
        raise HTTPException(
            status_code=400,
            detail="decision must be 'approved' or 'rejected'",
        )
    by = request.responded_by
    if by.kind not in CALLER_RESPONDER_KINDS:
        raise HTTPException(
            status_code=400,
            detail=(f"responded_by.kind must be one of {list(CALLER_RESPONDER_KINDS)}; "
                    f"{by.kind!r} is recorded by the server itself"),
        )
    db = get_autonomous_db()
    if db.get_gate(gate_id) is None:
        raise HTTPException(status_code=404, detail=f"gate {gate_id} not found")
    try:
        gate = db.respond_to_gate(gate_id, request.decision, notes=request.notes,
                                  responded_by=(by.kind, by.name))
    except GateAlreadyDecidedError as e:
        raise HTTPException(
            status_code=409,
            detail=(f"gate {gate_id} is already {e.gate.status.value}; "
                    f"this {request.decision} response was not applied"),
        )
    logger.info("Gate %s %s by %s:%s", gate_id, request.decision, by.kind, by.name)
    return gate.model_dump(mode="json")


@router.get("/v1/autonomous/specs/{spec_id}/events",
            dependencies=[Depends(verify_admin_key)])
def get_spec_events(spec_id: str, limit: int = 100) -> list[dict]:
    db = get_autonomous_db()
    if db.get_spec(spec_id) is None:
        raise HTTPException(status_code=404, detail=f"spec {spec_id} not found")
    events = db.list_recent_events(spec_id=spec_id, limit=limit)
    return [e.model_dump(mode="json") for e in events]
