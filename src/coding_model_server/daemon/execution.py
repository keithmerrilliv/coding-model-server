"""The EXECUTING state machine: bootstrap a spec's tasks, start the next one, check its gate,
and route gate rejections and retries.

Moved out of orchestrator_daemon.py (DEV-1007).
"""
from __future__ import annotations

import logging
from coding_model_autonomous import (
    Database,
    EventKind,
    GateStatus,
    GateType,
    SpecStatus,
    TaskStatus,
)
from coding_model_autonomous.models import Spec, Task
from coding_model_autonomous import (
    delivery, settings,
)
from coding_model_server.daemon import common
from coding_model_server.daemon import core
from coding_model_server.daemon import delivery_stage
from coding_model_server.daemon import policy_gate
from coding_model_server.daemon import spend_gate
from coding_model_server.daemon import reviewer_stage
from coding_model_server.daemon import implementer_stage
from coding_model_server.daemon import architect_stage
from coding_model_autonomous import outcome as _outcome
from coding_model_autonomous.outcome import (
    Failure, FailureClass, classify_exception,
)

logger = logging.getLogger("orchestrator")


# Maps task role → which gate type to create after the agent finishes.
_ROLE_TO_GATE_TYPE = {
    "architect": GateType.DESIGN_APPROVAL,
    "implementer": GateType.CODE_REVIEW,
    "reviewer": GateType.RELEASE_APPROVAL,
}


def _crash_recoveries_used(db: Database, spec_id: str, task_id: str) -> int:
    """How many times THIS task has actually been recovered from RUNNING.

    Counted from recovery's own records, not from `task.retry_count` (DEV-558).
    That counter is shared with human gate rejections, DEV-468's upstream
    routing and the parse-failure path, so capping crash recovery on it made
    the cap fire for reasons that had nothing to do with crashing.

    Run 12 is the case: five design-gate rejections — every one a substantive
    human review — left `retry_count` at 5, and the first SIGKILL after that
    read as "crash-recovered 6 times (MAX_RETRIES=5)" and failed the spec. It
    had crashed once. The counts are worse than merely mixed, they are
    anti-correlated with the cap's purpose: the specs accumulating retries are
    the ones getting the most review, i.e. the least likely to be a crash loop
    and the most expensive to discard.

    Recovery records piggyback on AGENT_RAN with `model_call: False`, which is
    the convention EventKind documents for anomaly and routing records. Tasks
    recovered before this shipped carry no marker and so read as 0 — under-
    counting, which errs toward tolerance rather than toward discarding work.
    """
    return _outcome.count_own_records(
        db, spec_id, EventKind.AGENT_RAN,
        lambda p: p.get("role") == "crash_recovery",
        what="recovery cap", task_id=task_id)


def _process_executing(db: Database, spec: Spec) -> None:
    """Drive a spec through its task DAG while it's in EXECUTING state.

    On each tick we:
      1. Bootstrap tasks from the YAML if they don't exist yet.
      2. Find the first non-finished task.
      3. Either start it, check its review gate, or handle crash recovery.
    """
    tasks = db.list_tasks_for_spec(spec.id)
    # Bootstrap when there are no tasks (fresh spec) OR every task is SKIPPED.
    # Nothing invalidates a task DAG wholesale mid-execution today, but a DAG
    # of only DONE+SKIPPED tasks would make _find_current_task return None and
    # the spec would be falsely marked DONE without running its plan.
    if not tasks or all(t.status == TaskStatus.SKIPPED for t in tasks):
        _bootstrap_tasks(db, spec)
        return

    current = _find_current_task(tasks)
    if current is None:
        # DEV-919: "every task is done" only means the spec is done when the
        # tasks cover the plan. A bootstrap cut short before it became one
        # commit left a prefix, and the prefix finishing read as the whole.
        owed = _phases_without_tasks(spec, tasks)
        if owed:
            with db.transaction():
                _create_phase_tasks(db, spec, owed)
            common._anomaly(db, spec, None, "reconciler", anomaly="task_dag_completed",
                     had=len(tasks), added=len(owed))
            logger.error("spec %s: every task is done but the plan has %d "
                         "more phase(s) with no task — created them instead "
                         "of marking the spec DONE (DEV-919)", spec.id,
                         len(owed))
            return
        # All tasks done — mark spec done, then deliver (DEV-535). Delivery
        # comes AFTER the terminal transition and fails open: the run's
        # verification stands whether or not the last hop lands, and a
        # delivery wedge must never block the state machine.
        #
        # The debt is recorded BEFORE the transition: a push outlasts the
        # shutdown grace many times over, and once the spec is DONE nothing
        # in this function runs for it again. The record is what lets
        # _deliver_owed finish a delivery a restart cut off. It is
        # best-effort for the same fail-open reason — failing to write it
        # must not keep a finished spec out of DONE.
        logger.info("spec %s: all tasks completed, marking DONE", spec.id)
        try:
            delivery.request_delivery(db, spec.id, "release")
        except Exception:
            logger.exception("spec %s: could not record that delivery is "
                             "owed — an interrupted delivery will not be "
                             "retried", spec.id)
        db.update_spec_status(spec.id, SpecStatus.DONE)
        try:
            delivery_stage._attempt_delivery(db, spec)
        except Exception:
            logger.exception("spec %s: delivery step crashed (spec stays "
                             "DONE; artifacts remain in the workspace)",
                             spec.id)
        return

    if current.status == TaskStatus.PENDING:
        # DEV-973: the one place a spec's spend can stop it, and only here,
        # between tasks. A call already running is never interrupted.
        if spend_gate.blocked(db, spec):
            return
        # DEV-1115: a task requeued by a runner outage at the existing-file
        # fetch waits out its backoff instead of re-probing on every tick.
        if _outcome.outage_wait_seconds(db, spec.id, current) > 0:
            return
        _start_task(db, spec, current)
    elif current.status == TaskStatus.RUNNING:
        # Shouldn't happen in normal operation: the scheduler never starts a
        # second pass for a spec whose pass is still running. If we see
        # RUNNING here, the daemon crashed mid-call. Each reset
        # burns a recovery (DEV-193): a task whose agent call deterministically
        # crashes the daemon otherwise loops RUNNING → crash → systemd
        # restart → PENDING forever — restarts more than 60s apart never
        # trip StartLimitBurst, so nothing else bounds the loop.
        #
        # The budget is recovery's OWN count, not task.retry_count (DEV-558).
        # See _crash_recoveries_used: that field is shared with human gate
        # rejections, so capping on it meant a well-reviewed spec had no crash
        # tolerance left and died on the next restart — which is how run 12
        # ended after six designs and five rounds of review.
        _recover_task(db, spec, current, "stuck in RUNNING (crash recovery?)")
    elif current.status == TaskStatus.BLOCKED_ON_REVIEW:
        _check_execution_gate(db, spec, current)
    elif current.status == TaskStatus.FAILED:
        # DEV-919: nothing above acts on a FAILED task, so a spec whose
        # termination was cut off between the task write and the spec write
        # sat in EXECUTING for good, with no gate and no log line. A task
        # only fails as part of ending its spec, so finish ending it.
        common._abort(db, spec, current,
               f"task {current.id} ({current.role}) is FAILED but the spec was "
               f"still EXECUTING — an interrupted termination; closing the "
               f"spec", phase="reconcile", role=current.role)


def _recover_task(db: Database, spec: Spec, task, why: str) -> None:
    """Send a task the daemon lost track of back to PENDING, within a budget.

    Two states reach this: RUNNING at tick time, which means the daemon died
    mid-call, and BLOCKED_ON_REVIEW with no gate to answer (DEV-919). Both are
    the daemon's fault, not the model's, and both re-run the agent.
    """
    recoveries = _crash_recoveries_used(db, spec.id, task.id)
    if recoveries >= settings.MAX_RETRIES:
        logger.error("spec %s: task %s crash-recovered %d times "
                     "(MAX_RETRIES=%d) — failing the spec instead of "
                     "looping", spec.id, task.id, recoveries,
                     settings.MAX_RETRIES)
        _outcome.terminate(db, spec, task, Failure(
            FailureClass.ABORTED, task.role, "daemon",
            f"crash-recovered {recoveries} times (MAX_RETRIES={settings.MAX_RETRIES})"))
        return
    # retry_count still advances: it is the general "this task was sent
    # back" counter that rotation and the parse-failure path read. Only
    # the CAP above moved off it.
    db.increment_task_retry(task.id)
    common._anomaly(db, spec, task, "crash_recovery", recovery=recoveries + 1,
             max_recoveries=settings.MAX_RETRIES, retry_count=task.retry_count + 1,
             why=why)
    logger.warning("spec %s: task %s %s, resetting to PENDING (recovery "
                   "%d/%d, retry_count now %d)", spec.id, task.id, why,
                   recoveries + 1, settings.MAX_RETRIES, task.retry_count + 1)
    db.update_task_status(task.id, TaskStatus.PENDING)


def _bootstrap_tasks(db: Database, spec: Spec) -> None:
    """Parse the planner's YAML into Task rows."""
    import yaml as _yaml
    if not spec.normalized_yaml:
        # State machine reached EXECUTING without a plan (a hand-edited DB
        # row). Without this guard, safe_load(None)
        # returns None and plan.get("phases") AttributeErrors with a stack
        # trace that's hard to read in the daemon log.
        common._abort(db, spec, None, "EXECUTING with no normalized_yaml", phase="bootstrap")
        return
    plan = _yaml.safe_load(spec.normalized_yaml)
    if not isinstance(plan, dict):
        common._abort(db, spec, None,
               f"normalized_yaml is not a dict (got {type(plan).__name__})",
               phase="bootstrap")
        return
    phases = plan.get("phases", [])
    if not phases:
        common._abort(db, spec, None, "plan YAML has no phases", phase="bootstrap")
        return
    # Non-mapping phase entries — `phases: [design, implement, test]` is
    # plausible LLM output — used to AttributeError on phase.get() every
    # tick: exception caught and logged, no tasks created, spec never
    # failing and never progressing. Fail it once, loudly (DEV-140).
    bad = [p for p in phases if not isinstance(p, dict)]
    if bad:
        common._abort(db, spec, None,
               f"plan phases must be mappings, got {', '.join(type(p).__name__ for p in bad)}",
               phase="bootstrap")
        return
    # DEV-919: a role nothing runs used to be found when its task started,
    # which set the task FAILED and left the spec EXECUTING with nothing to do.
    unknown = sorted({str(p.get("role", "implementer")) for p in phases}
                     - set(_ROLE_TO_GATE_TYPE))
    if unknown:
        common._abort(db, spec, None,
               f"plan names role(s) no agent runs: {', '.join(unknown)} "
               f"(known: {', '.join(_ROLE_TO_GATE_TYPE)})", phase="bootstrap")
        return
    # All or none: one commit per task let a crash leave the first few, which
    # then ran to completion and read as a finished spec.
    with db.transaction():
        _create_phase_tasks(db, spec, phases)
    logger.info("spec %s: bootstrapped %d tasks from plan YAML",
                spec.id, len(phases))


def _create_phase_tasks(db: Database, spec: Spec, phases: list) -> None:
    for phase in phases:
        role = phase.get("role", "implementer")
        db.create_task(
            spec_id=spec.id,
            agent=settings.role_to_agent(role),
            role=role,
            title=phase.get("name", role),
            description=str(phase.get("success", "")),
            execution_target=phase.get("execution_target", "server"),
        )


def _phases_without_tasks(spec: Spec, tasks: list) -> "list | None":
    """The plan's phases that have no task row, or None when that cannot be told.

    Tasks are created in plan order, so a bootstrap that was cut short leaves a
    prefix. Anything else (more tasks than phases, a role that does not line
    up, a plan that no longer parses) is not a shape this can complete, and the
    caller leaves the spec as it found it.
    """
    import yaml as _yaml
    try:
        plan = _yaml.safe_load(spec.normalized_yaml or "")
    except _yaml.YAMLError:
        return None
    phases = plan.get("phases") if isinstance(plan, dict) else None
    if not isinstance(phases, list) or not all(isinstance(p, dict) for p in phases):
        return None
    if len(tasks) > len(phases):
        return None
    for task, phase in zip(tasks, phases):
        if task.role != phase.get("role", "implementer"):
            return None
    return phases[len(tasks):]


def _find_current_task(tasks: list) -> "Task | None":
    """Return the first task that isn't DONE or SKIPPED, or None."""
    for t in tasks:
        if t.status not in (TaskStatus.DONE, TaskStatus.SKIPPED):
            return t
    return None


def _start_task(db: Database, spec: Spec, task) -> None:
    """Call the appropriate agent, parse the response, create artifacts
    and a review gate. Synchronous: it blocks this spec's SpecScheduler
    worker for the whole inference call, but not the tick or other specs.
    """
    # Compare-and-set claim (DEV-142): a second poller (manual debug run
    # beside the systemd unit) racing this tick must lose here, not both
    # call the agent and double-create gates/Jira issues.
    if not db.claim_task(task.id):
        logger.warning("spec %s: task %s was claimed by another poller — skipping",
                       spec.id, task.id)
        return
    spec_dir = db.spec_dir(spec.id)

    try:
        if task.role == "architect":
            architect_stage._run_architect(db, spec, task, spec_dir)
        elif task.role == "implementer":
            implementer_stage._run_implementer(db, spec, task, spec_dir)
        elif task.role == "reviewer":
            reviewer_stage._run_reviewer(db, spec, task, spec_dir)
        else:
            logger.error("spec %s: unknown role %r for task %s",
                         spec.id, task.role, task.id)
            db.update_task_status(task.id, TaskStatus.FAILED)
    except Exception as e:
        # DEV-629: one catch site, one classifier. A shutdown, a dead
        # transport, a 4xx/5xx, a choices-less 200 and a daemon bug are all
        # "nothing was judged" — the task goes back to PENDING with its
        # budget untouched, and only a run of them parks it behind a gate.
        failure = classify_exception(e, role=task.role)
        if failure.cls is FailureClass.UNKNOWN_EXCEPTION:
            logger.exception("spec %s: task %s (%s) raised %s — classified as a "
                             "daemon fault, not a verdict", spec.id, task.id,
                             task.role, type(e).__name__)
        elif failure.cls is FailureClass.SHUTDOWN:
            logger.info("spec %s: task %s (%s) interrupted by shutdown (%s) — "
                        "resetting to PENDING", spec.id, task.id, task.role, e)
        core._dispose(db, spec, db.get_task(task.id) or task, failure)


def _latest_task_clarification(db: Database, spec_id: str, task_id: str):
    """Newest CLARIFICATION gate bound to *task_id*.

    outcome.park is the only creator of CLARIFICATION gates with a task_id: it
    parks an attempt whose consecutive failures gave no verdict. The planner
    and architect feedback synthetics are spec-level (task_id None) and must
    not match here.
    """
    gates = [g for g in db.list_gates_for_spec(spec_id, GateType.CLARIFICATION)
             if g.task_id == task_id]
    return gates[-1] if gates else None


def _resume_from_clarification(db: Database, spec: Spec, task) -> None:
    """A human approved a parked task's clarification gate: re-run the task.

    The gate's prompt names the infrastructure fault behind the no-verdicts,
    so approving it means "fixed, try again". Before DEV-122 an approval was
    read by nothing and the spec sat in EXECUTING forever.
    """
    logger.info("spec %s: clarification approved for task %s — re-running %s",
                spec.id, task.id, task.role)
    db.update_task_status(task.id, TaskStatus.PENDING)


def _check_execution_gate(db: Database, spec: Spec, task) -> None:
    """Check the review gate for a task in BLOCKED_ON_REVIEW."""
    # outcome.park leaves the task here with a CLARIFICATION gate bound to
    # it — that gate, not the role's review gate, is what this tick must
    # read. Before DEV-122 only the role gate was consulted, so the human's
    # answer was read by nothing and the spec wedged in EXECUTING.
    clar = _latest_task_clarification(db, spec.id, task.id)
    if clar is not None and clar.status != GateStatus.CANCELLED:
        if clar.status == GateStatus.PENDING:
            return  # waiting on the human's answer
        if clar.status == GateStatus.APPROVED:
            db.cancel_gate(clar.id)  # consume first — never process twice
            _resume_from_clarification(db, spec, task)
            return
        # REJECTED: the gate says "reject to abort".
        db.cancel_gate(clar.id)
        logger.warning("spec %s: clarification rejected by human — aborting",
                       spec.id)
        _outcome.terminate(db, spec, task, Failure(
            FailureClass.ABORTED, task.role, "gate",
            "clarification rejected by the human"))
        return

    gate_type = _ROLE_TO_GATE_TYPE.get(task.role)
    if gate_type is None:
        logger.error("spec %s: no gate type for role %r", spec.id, task.role)
        db.update_task_status(task.id, TaskStatus.FAILED)
        return

    gate = common._latest_gate_of_type(db, spec.id, gate_type)
    if gate is not None and gate.status == GateStatus.PENDING:
        # Waiting on a person, unless a policy rule covers this gate
        # (DEV-980); its approval is read on the next tick like any other.
        policy_gate.maybe_answer(db, spec, gate)
        return
    if gate is None or gate.status == GateStatus.CANCELLED:
        # DEV-919: parked, with nothing for anyone to answer. "No gate" used
        # to read as "waiting on the human", so the spec waited for good. The
        # agent's output was never offered for review, so the task runs again.
        _recover_task(
            db, spec, task,
            f"is BLOCKED_ON_REVIEW with "
            f"{'no' if gate is None else 'only a cancelled'} "
            f"{gate_type.value} gate and no clarification gate")
        return

    if gate.status == GateStatus.APPROVED:
        logger.info("spec %s: task %s (%s) approved, marking done",
                    spec.id, task.id, task.role)
        db.update_task_status(task.id, TaskStatus.DONE)
        if task.role == "architect":
            # DEV-569: the design round is over — the human's rejection notes
            # for it must not leak into a later architect re-run (a build-
            # failure revision months of context away would re-litigate them).
            try:
                (db.spec_dir(spec.id) / "human_design_feedback.md").unlink(
                    missing_ok=True)
            except OSError:
                pass
    elif gate.status == GateStatus.REJECTED:
        _handle_gate_rejection(db, spec, task, gate)
        # If handling left the task parked in BLOCKED_ON_REVIEW, retire the
        # rejected gate: leaving it REJECTED would re-run
        # _handle_gate_rejection on it every tick (DEV-122). Rejections that
        # moved the task on (retry paths) keep their gate: _run_implementer
        # reads REJECTED CODE_REVIEW gates for notes.
        fresh = db.get_task(task.id)
        if fresh is not None and fresh.status == TaskStatus.BLOCKED_ON_REVIEW:
            db.cancel_gate(gate.id)


def _handle_gate_rejection(db: Database, spec: Spec, task, gate) -> None:
    """A human rejected a review gate: a verdict (DEV-629)."""
    _persist_human_design_feedback(db, spec, task, gate)
    core._dispose(db, spec, task, _gate_rejection(task, gate))


def _persist_human_design_feedback(db: Database, spec: Spec, task, gate) -> None:
    # DEV-569: human design-rejection notes get their own persistent file.
    # design_review_feedback.md is a consume-once slot with four writers,
    # and a testability bounce after the rejection used to overwrite the
    # human's notes with seam findings, regenerating the design blind
    # (run 14, spec_e257f925). This file is read WITHOUT deletion on every
    # architect pass and cleared only when a design gate is approved.
    if task.role == "architect" and (gate.reviewer_notes or "").strip():
        try:
            (db.spec_dir(spec.id) / "human_design_feedback.md").write_text(
                gate.reviewer_notes)
        except OSError as e:
            logger.warning("spec %s: could not persist human design "
                           "feedback: %s", spec.id, e)


def _gate_rejection(task, gate) -> Failure:
    notes = gate.reviewer_notes or ""
    first = notes.strip().splitlines()
    detail = first[0] if first else f"{gate.gate_type.value} rejected"
    if task.role == "architect":
        return Failure(FailureClass.REVIEW_REJECTED, "architect", "gate", detail,
                       feedback=notes)
    if task.role == "implementer":
        # The human's REJECTED code_review gate already carries the notes
        # _run_implementer reads, so `dispose` opens no synthetic copy of it
        # (DEV-684). A rejection with no notes is the exception: the retry
        # reads the newest rejected gate that HAS notes, and without a copy
        # carrying the stand-in text it would pick up an older attempt's.
        return Failure(FailureClass.REVIEW_REJECTED, "implementer", "gate", detail,
                       feedback=notes or "Rejected at the code review gate.",
                       extra={"gate_carries_notes": bool(notes.strip())})
    return Failure(FailureClass.REVIEW_REJECTED, "reviewer", "gate", detail,
                   feedback=notes or "Rejected at the release gate.",
                   charge_role="implementer")
