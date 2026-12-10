"""Small helpers every daemon stage uses: abort and anomaly records, gate prompts,
truncation notes, and the shutdown flag SIGTERM sets.

Moved out of orchestrator_daemon.py (DEV-1007).
"""
from __future__ import annotations

import logging
import signal

from coding_model_autonomous import (
    Database,
    EventKind,
    GateStatus,
    GateType,
)
from coding_model_autonomous import outcome as _outcome
from coding_model_autonomous.models import ReviewGate, Spec, Task
from coding_model_autonomous.outcome import (
    Failure,
    FailureClass,
)

logger = logging.getLogger("orchestrator")


def _abort(db: Database, spec: Spec, task: "Task | None", detail: str, *,
           phase: str, role: str = "daemon") -> None:
    """A structural abort: the spec cannot go on for a reason no agent caused.

    outcome.terminate logs it at ERROR, records ONE row saying why and closes
    every in-flight task (DEV-652, DEV-532), so a caller needs no log line of
    its own.
    """
    _outcome.terminate(db, spec, task, Failure(
        FailureClass.ABORTED, role, "daemon", detail, phase=phase))


def _anomaly(db: Database, spec: Spec, task: "Task | None", role: str,
             **fields) -> None:
    """Record something the daemon itself did or refused: an AGENT_RAN event
    with ``model_call: False``, so telemetry never counts it as a model call."""
    db.record_event(EventKind.AGENT_RAN, spec_id=spec.id,
                    task_id=task.id if task is not None else None,
                    payload={"role": role, "model_call": False, **fields})


def _format_plan_gate_prompt(spec: Spec, yaml_text: str, tier_block: str = "") -> str:
    return (
        f"## Plan ready for review: {spec.title}\n\n"
        f"Spec ID: `{spec.id}`\n\n"
        f"{tier_block}"
        f"The planner has produced the following plan. Approve to begin "
        f"execution, or reject with notes to ask for changes (the planner "
        f"will re-run with your notes).\n\n"
        f"```yaml\n{yaml_text}\n```\n"
    )


def _format_clarification_gate_prompt(spec: Spec, questions: list[str]) -> str:
    """Markdown a human will see when reviewing a clarification gate.

    The numbered questions inside the fenced code block are the canonical
    form: ``_collect_clarification_rounds`` parses them back out on re-run.
    """
    qblock = "\n".join(f"{i+1}. {q}" for i, q in enumerate(questions))
    return (
        f"## Clarification needed: {spec.title}\n\n"
        f"Spec ID: `{spec.id}`\n\n"
        f"The planner needs more information before producing a plan. "
        f"Approve this gate with `--notes` containing your answers (numbered "
        f"or freeform — the planner will read them in context). Reject the "
        f"gate to cancel the spec.\n\n"
        f"### Questions\n\n"
        f"```\n{qblock}\n```\n"
    )


def _collect_clarification_rounds(db: Database, spec_id: str) -> list[tuple[str, str]]:
    """Build the (questions, answers) round list for a planner re-run.

    Walks every clarification gate for this spec in chronological order and
    returns the ones that have a recorded answer. Pending gates are skipped
    — they're what we'd be waiting on, so they cannot be a "previous round."
    """
    rounds: list[tuple[str, str]] = []
    for gate in db.list_gates_for_spec(spec_id, GateType.CLARIFICATION):
        if gate.reviewer_notes is None or gate.status != GateStatus.APPROVED:
            continue
        rounds.append((gate.prompt_md, gate.reviewer_notes))
    return rounds


def _latest_gate_of_type(db: Database, spec_id: str,
                         gate_type: GateType) -> ReviewGate | None:
    gates = db.list_gates_for_spec(spec_id, gate_type)
    return gates[-1] if gates else None


def _note_truncation(db: Database, spec: Spec, task, role: str,
                     meta: dict, max_tokens: int) -> None:
    """Record an OUTPUT_TRUNCATED event when an agent response hit max_tokens.

    ``meta`` is the dict ``call_agent`` populated. A finish_reason of "length"
    means the model was cut off mid-output — for the implementer/synthesizer
    that usually leaves the last ``<<<FILE>>>`` block unterminated, which the
    reviewer then reports as a (phantom) "missing file" FAIL. Surfacing
    truncation as its own event lets the operator see the real cause instead
    of chasing the false negative, and gives the stats layer a signal to tune
    the budget against.
    """
    if not meta.get("truncated"):
        return
    agent = meta.get("agent")
    db.record_event(
        EventKind.OUTPUT_TRUNCATED,
        spec_id=spec.id,
        task_id=getattr(task, "id", None),
        payload={"role": role, "agent": agent, "max_tokens": max_tokens,
                 "finish_reason": meta.get("finish_reason")},
    )
    # NB: raising the budget is usually the WRONG fix. A model that hits
    # max_tokens on a small file is generating degenerately (e.g. a reasoning
    # model exhausting the budget inside <think>) — a bigger budget just feeds a
    # longer loop. Check `agent` first; the per-file path now rotates instead.
    logger.warning(
        "spec %s: agent=%s %s output truncated at max_tokens=%d "
        "(finish_reason=length) — possible degenerate generation; check the "
        "agent before raising the budget",
        spec.id, agent, role, max_tokens,
    )


class _ShutdownFlag:
    """Shared flag flipped by SIGTERM/SIGINT handlers."""
    def __init__(self) -> None:
        self.set = False

    def install_handlers(self) -> None:
        signal.signal(signal.SIGINT, self._handle)
        signal.signal(signal.SIGTERM, self._handle)

    def _handle(self, signum, frame):
        logger.info("received signal %d, shutting down after this tick", signum)
        self.set = True


# Module-level so long-running work deep inside a tick (the per-file
# manifest chain) can notice a pending SIGTERM between agent calls instead
# of letting systemd's stop timeout escalate to SIGKILL mid-run (DEV-141).
_shutdown_flag = _ShutdownFlag()
