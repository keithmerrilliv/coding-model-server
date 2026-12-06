#!/usr/bin/env python3
"""coding-model-orchestrator daemon.

Long-running process that drives autonomous-mode specs through their state
machine. The full pipeline (plan → architect → implementer → reviewer, with
retries routed by outcome.dispose) lives here.

State transitions:

    PENDING_PLAN ──┬──> NEEDS_CLARIFICATION  (planner asked questions)
                   ├──> PLAN_REVIEW           (planner produced YAML)
                   └──> FAILED                (planner output unparseable)

    NEEDS_CLARIFICATION ──┬──> PENDING_PLAN   (clarification gate approved
                          │                    → re-run planner with answers)
                          └──> CANCELLED       (clarification gate rejected)

    PLAN_REVIEW ──┬──> EXECUTING               (plan approved)
                  └──> PENDING_PLAN            (plan rejected → planner re-runs
                                                with rejection notes as a
                                                clarification round)

    EXECUTING ──> [architect → review-gate → implementer → review-gate →
                   reviewer → review-gate → COMPLETED, with retries on
                   review rejection or test failure routed by outcome.dispose]

The daemon talks to the coding_model_autonomous SQLite store directly (it shares
the file with coding-model-server) and to the coding-model-server inference HTTP API for
calling each agent. It must NOT serve HTTP itself.
"""
from __future__ import annotations

import logging
import os
import threading
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

try:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
except OSError:
    # Unreadable is fine and expected under systemd: the unit already
    # delivers these values via EnvironmentFile (read by the manager BEFORE
    # the namespace is set up), and the .env paths are listed in
    # InaccessiblePaths so LLM-authored test code can't read the secrets if
    # the bwrap sandbox is bypassed (DEV-174). This call is the fallback for
    # manual runs; a PermissionError here must not kill the daemon at import.
    pass


from coding_model_autonomous import (
    Database,
    EventKind,
    GateStatus,
    GateType,
    SpecStatus,
    TaskStatus,
)
from coding_model_autonomous.models import Spec, Task
from coding_model_autonomous.jira_client import (
    AtlassianApiJiraClient,
    FakeJiraClient,
    JiraClient,
)
from coding_model_autonomous.jira_sync import JiraSync
from coding_model_autonomous import (
    delivery, settings, test_runner,
)

from coding_model_server.daemon import common
from coding_model_server.daemon import core
from coding_model_server.daemon import planning
from coding_model_server.daemon import delivery_stage
from coding_model_server.daemon import reviewer_stage
from coding_model_server.daemon import implementer_stage
from coding_model_server.daemon import architect_stage
from coding_model_autonomous import outcome as _outcome
from coding_model_autonomous import diagnostics as _diagnostics
from coding_model_autonomous import context as _context
from coding_model_autonomous.outcome import (
    Failure, FailureClass, classify_exception,
)

# ── Configuration ────────────────────────────────────────────────────────────

POLL_INTERVAL = float(os.getenv("ORCHESTRATOR_POLL_INTERVAL", "5"))
# How often to re-announce gates still waiting on a human (DEV-430). Well
# above POLL_INTERVAL on purpose: the point is a periodic reminder, not a
# per-tick log line.
GATE_REPORT_INTERVAL = float(os.getenv("ORCHESTRATOR_GATE_REPORT_INTERVAL", "300"))
# Per-spec worker pool size (DEV-393). Small on purpose: agent calls all
# queue on the same llama-server anyway, so extra workers buy nothing but
# GPU-queue depth — the win is that cheap state transitions (gate approvals,
# bootstraps) no longer wait behind another spec's long agent call.
SPEC_WORKERS = int(os.getenv("ORCHESTRATOR_SPEC_WORKERS", "4"))
LOG_LEVEL = os.getenv("ORCHESTRATOR_LOG_LEVEL", "INFO").upper()

logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s - orchestrator - %(levelname)s - %(message)s",
)
logger = logging.getLogger("orchestrator")


# ── Structural aborts and daemon-side events ─────────────────────────────────


# ── Gate prompt formatting ───────────────────────────────────────────────────


# ── Helpers ──────────────────────────────────────────────────────────────────


# ── State machine handlers ───────────────────────────────────────────────────


_change_surface_path_rows = _context.change_surface_path_rows


# ── Main loop ────────────────────────────────────────────────────────────────


class SpecScheduler:
    """Runs each spec's per-tick pass on its own worker (DEV-393).

    The tick loop used to call every processor synchronously, so one spec's
    long agent call froze every other spec — an observed retries-exhausted
    synthesis (~195k-token prompt, ~8 min of prefill before generation even
    started) left an already-approved plan gate unprocessed for 12+ minutes,
    and from the outside the starved queue was indistinguishable from a hang.

    One pass per spec at a time (the in-flight registry) is the only ordering
    the state machine needs; across specs the DB is the shared state, and its
    WAL + thread-local connections already serve the heartbeat and Jira-sync
    threads.

    Not thread-safe by design: submit/reap/drain run on the tick thread only.
    """

    # How often reap() names a still-busy spec in the log.
    BUSY_LOG_INTERVAL = 60.0

    def __init__(self, max_workers: "int | None" = None):
        self._pool = ThreadPoolExecutor(
            max_workers=max_workers or SPEC_WORKERS,
            thread_name_prefix="spec-worker",
        )
        # spec_id -> (future, pass label, monotonic start, last busy-log)
        self._in_flight: dict[str, list] = {}

    def submit(self, spec_id: str, label: str, fn, /, *args) -> bool:
        """Queue one pass for a spec; refused while a pass is in flight."""
        if spec_id in self._in_flight:
            return False
        fut = self._pool.submit(fn, *args)
        now = time.monotonic()
        self._in_flight[spec_id] = [fut, label, now, now]
        return True

    def reap(self) -> None:
        """Drop finished passes and name the still-busy specs in the log, so
        a starved queue reads differently from a crashed daemon."""
        now = time.monotonic()
        for spec_id, entry in list(self._in_flight.items()):
            fut, label, started, last_logged = entry
            if fut.done():
                del self._in_flight[spec_id]
                if fut.cancelled():
                    # A queued pass cancelled by the bounded drain (DEV-559)
                    # never ran; the spec is untouched and re-queues next
                    # start. fut.exception() would raise CancelledError.
                    continue
                exc = fut.exception()
                if exc is not None:
                    # _run_spec_pass catches processor errors; anything that
                    # still escaped (e.g. the FAILED write itself) surfaces
                    # here instead of dying silently in the Future.
                    logger.error("spec %s: %s pass crashed: %r",
                                 spec_id, label, exc)
            elif now - last_logged >= self.BUSY_LOG_INTERVAL:
                logger.info("spec %s: %s pass still running (%.0fs)",
                            spec_id, label, now - started)
                entry[3] = now

    def drain(self, grace_seconds: float = 20.0) -> bool:
        """Bounded wait for in-flight passes (DEV-559).

        SIGTERM used to mean 'after the current work', which against an
        8–10 minute architect call meant TimeoutStopSec=30 escalated to
        SIGKILL on every mid-generation restart — the graceful path was
        decorative for the one role that most needed it, and the unit
        logged `Failed with result 'timeout'` on ordinary redeploys.

        The grace is NOT for finishing a model call; it is for short work —
        DB rows, artifact writes — to land so the store stays consistent
        (the reason the wait must not simply be dropped). Anything still
        running after the grace is left RUNNING for crash recovery, which
        since DEV-558 charges its own counter: one requeued generation,
        never a spec.

        Returns True when everything drained inside the grace.
        """
        self._pool.shutdown(wait=False, cancel_futures=True)
        deadline = time.monotonic() + grace_seconds
        while time.monotonic() < deadline:
            self.reap()
            if not self._in_flight:
                return True
            time.sleep(0.25)
        remaining = [f"{sid} ({entry[1]})"
                     for sid, entry in self._in_flight.items()]
        logger.warning(
            "graceful-stop grace (%.0fs) expired with %d pass(es) still "
            "running: %s — exiting cleanly anyway; crash recovery requeues "
            "each at the cost of one recovery (DEV-558/DEV-559)",
            grace_seconds, len(remaining), ", ".join(remaining))
        return False


def tick(db: Database, scheduler: "SpecScheduler | None" = None) -> None:
    """One pass over the spec table. Idempotent — safe to call any time.

    With a scheduler (the daemon), each spec's pass runs on its own worker
    so one spec's long agent call cannot starve the rest (DEV-393); a spec
    whose previous pass is still running is skipped, never double-processed.
    Without one (tests, one-shot callers), everything runs inline as before.
    """
    # (status to walk, log label, processor, spec status to set on error).
    # Built per call, not at module level: _process_executing is defined
    # further down, and late binding is what lets tests stub the processors.
    passes = (
        # Clarification before planner: inline, an approved clarification
        # gate moves a spec to PENDING_PLAN in time for the planner pass of
        # the SAME tick. Scheduled, it lands next tick — one POLL_INTERVAL,
        # not a stall.
        (SpecStatus.NEEDS_CLARIFICATION, "clarification",
         planning._process_needs_clarification, None),
        (SpecStatus.PENDING_PLAN, "planner", planning._process_pending_plan,
         SpecStatus.FAILED),
        (SpecStatus.PLAN_REVIEW, "plan-review", planning._process_plan_review, None),
        (SpecStatus.EXECUTING, "execution", _process_executing, None),
    )
    if scheduler is not None:
        scheduler.reap()
    for status, label, processor, status_on_error in passes:
        for spec in db.list_specs(status=status):
            if scheduler is None:
                _run_spec_pass(db, spec.id, status, label, processor,
                               status_on_error)
            else:
                scheduler.submit(spec.id, label, _run_spec_pass,
                                 db, spec.id, status, label, processor,
                                 status_on_error)
    # After the passes, so a spec that just finished inline has its outcome
    # on record before anyone asks whether its delivery is still owed.
    try:
        delivery_stage._deliver_owed(db, scheduler)
    except Exception:
        logger.exception("owed-delivery check failed; continuing")


def _run_spec_pass(db: Database, spec_id: str, status: SpecStatus,
                   label: str, processor, status_on_error) -> None:
    """One spec's processing for one tick, with the per-state error policy.

    Re-fetches the spec first: a pass can wait behind a full worker pool
    while a gate decision or cancellation moves the spec on, and processing
    that stale snapshot would resurrect the old state.
    """
    try:
        spec = db.get_spec(spec_id)
        if spec is None or spec.status != status:
            return
        processor(db, spec)
    except Exception:
        logger.exception("spec %s: error during %s pass", spec_id, label)
        if status_on_error is not None:
            db.update_spec_status(spec_id, status_on_error)


# ── Execution state machine (Phase 2) ───────────────────────────────────────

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


# ── Implementation generation: single-call vs manifest/per-file (#4) ──────────


# Compiler warnings as signal (DEV-547).
_BUILD_WARNING_RE = _diagnostics.BUILD_WARNING_RE
_WARNING_DIAG_ID_RE = _diagnostics.WARNING_DIAG_ID_RE
_BLOCKING_WARNING_RES = _diagnostics.BLOCKING_WARNING_RES
_short_diagnostic_path = _diagnostics.short_diagnostic_path
_parse_build_warnings = _diagnostics.parse_build_warnings
_blocking_build_warnings = _diagnostics.blocking_build_warnings
# The build verdict: failed, completed, crashed, inconclusive.
_BUILD_FAILURE_RES = _diagnostics.BUILD_FAILURE_RES
_BARE_ERROR_RE = _diagnostics.BARE_ERROR_RE
_BUILD_COMPLETE_RES = _diagnostics.BUILD_COMPLETE_RES
_LINE_ATTRIBUTED_RE = _diagnostics.LINE_ATTRIBUTED_RE
_COMPILE_STAGE_ERROR_RE = _diagnostics.COMPILE_STAGE_ERROR_RE
_TEST_PROCESS_CRASH_RE = _diagnostics.TEST_PROCESS_CRASH_RE
_PYTEST_SUMMARY_RE = _diagnostics.PYTEST_SUMMARY_RE
_NODE_TEST_SUMMARY_RE = _diagnostics.NODE_TEST_SUMMARY_RE
_VITEST_SUMMARY_RE = _diagnostics.VITEST_SUMMARY_RE
_SWIFT_SUMMARY_RE = _diagnostics.SWIFT_SUMMARY_RE
# Pass rates (DEV-406, DEV-792).
_XCODEBUILD_CASE_RE = _diagnostics.XCODEBUILD_CASE_RE
_SWIFT_TESTING_RUN_RE = _diagnostics.SWIFT_TESTING_RUN_COUNT_RE
_SWIFT_TESTING_FAILED_RE = _diagnostics.SWIFT_TESTING_FAILED_RE
_XCTEST_EXECUTED_RE = _diagnostics.XCTEST_EXECUTED_RE
_swift_pass_rate = _diagnostics.swift_pass_rate
_test_pass_rate = _diagnostics.pass_rate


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
        return  # waiting on the human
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
        # _run_implementer reads; a synthetic copy would only duplicate it.
        return Failure(FailureClass.REVIEW_REJECTED, "implementer", "gate", detail,
                       feedback=notes or "Rejected at the code review gate.",
                       extra={"gate_carries_notes": True})
    return Failure(FailureClass.REVIEW_REJECTED, "reviewer", "gate", detail,
                   feedback=notes or "Rejected at the release gate.",
                   charge_role="implementer")


def _build_jira_client() -> JiraClient:
    """Construct the right Jira client based on environment configuration.

    If JIRA_URL / JIRA_EMAIL / JIRA_API_TOKEN are all set, use the real
    Atlassian client. Otherwise default to FakeJiraClient — the daemon
    still runs, the sync worker still runs, it just doesn't talk to a
    real Jira instance. This means we can develop and test against the
    fake without needing live credentials.
    """
    url = os.getenv("JIRA_URL", "").strip()
    email = os.getenv("JIRA_EMAIL", "").strip()
    token = os.getenv("JIRA_API_TOKEN", "").strip()
    project_key = os.getenv("JIRA_PROJECT_KEY", "AUTO").strip()

    if url and email and token:
        try:
            client: JiraClient = AtlassianApiJiraClient(
                url=url, email=email, api_token=token, project_key=project_key,
            )
            logger.info("Jira sync ENABLED (real client, project=%s)",
                        project_key)
            return client
        except Exception as e:
            logger.warning(
                "Jira credentials present but client init failed (%s); "
                "falling back to FakeJiraClient", e,
            )

    logger.info("Jira sync running with FakeJiraClient (no JIRA_URL/EMAIL/"
                "TOKEN configured) — events will not reach a real Jira "
                "instance, but the worker will run normally")
    return FakeJiraClient(project_key=project_key)


def _gate_age_minutes(gate) -> float:
    """Minutes since *gate* was created, or 0.0 if the timestamp is unusable."""
    created = getattr(gate, "created_at", None)
    if created is None:
        return 0.0
    try:
        if isinstance(created, str):
            created = datetime.fromisoformat(created)
        now = datetime.now(created.tzinfo) if created.tzinfo else datetime.now()
        return max(0.0, (now - created).total_seconds() / 60.0)
    except (ValueError, TypeError, AttributeError):
        # An age is a nicety; never let it break the report it decorates.
        return 0.0


def report_open_gates(db: Database, *, startup: bool = False) -> int:
    """Log every gate waiting on a human; return how many there are (DEV-430).

    A spec blocked on review is otherwise indistinguishable from an idle
    daemon: the blocked-on-review branch returns silently every tick, and the
    health endpoint stays green. On DEV-102 that read as "nothing to do" twice
    in one afternoon — once for 18 minutes after a restart, once for 12
    minutes with no restart involved, because the reviewer had no signal that
    a gate had opened.
    """
    try:
        gates = db.list_open_gates()
    except Exception:
        logger.exception("could not list open gates")
        return 0

    if not gates:
        if startup:
            logger.info("no review gates are waiting on a human")
        return 0

    prefix = "waiting on a human at startup" if startup else "still waiting on a human"
    for gate in gates:
        logger.warning("%s: gate %s (%s) on spec %s — %.0f min",
                       prefix, gate.id,
                       getattr(gate.gate_type, "value", gate.gate_type),
                       gate.spec_id, _gate_age_minutes(gate))
    return len(gates)


def _implementer_pin_is_usable() -> bool:
    """DEV-989: a pin is a measurement setting, so it is announced on every
    start, and a name the roster does not hold stops the daemon at startup
    instead of failing every implementer dispatch one retry at a time."""
    from coding_model_autonomous import retry_policy as _retry_policy
    from coding_model_server.config import Config
    pin = _retry_policy.IMPLEMENTER_PIN
    if not pin:
        return True
    if Config.AGENT_ALIASES.get(pin, pin) not in Config.AGENTS:
        logger.error("AUTONOMOUS_IMPLEMENTER_PIN=%r is not a roster agent — "
                     "refusing to start", pin)
        return False
    logger.warning("AUTONOMOUS_IMPLEMENTER_PIN=%r: every implementer attempt "
                   "goes to this agent and the rotation is off (DEV-989)", pin)
    return True


def main() -> int:
    logger.info("orchestrator daemon starting (poll=%.1fs)", POLL_INTERVAL)
    if not _implementer_pin_is_usable():
        return 1
    db = Database()
    logger.info("task store: %s", db.db_path)
    logger.info("workspace:  %s", db.workspace_root)

    # Single-instance guard (DEV-142): the DB's one-writer story was an
    # assumption, not enforced — a manual debug run beside the systemd unit
    # gave two pollers double-processing every PENDING task. The flock dies
    # with the process, so a crashed daemon never wedges the lock.
    import fcntl
    lock_path = Path(db.db_path).with_suffix(".lock")
    # "a", never "w": mode "w" truncates at open, before the flock decides who
    # owns the file — a refused second start still wiped the live daemon's
    # recorded pid, destroying the one diagnostic the file exists to carry.
    lock_file = open(lock_path, "a")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logger.error(
            "another orchestrator daemon already holds %s — refusing to "
            "start a second poller (stop the systemd unit first: "
            "systemctl stop coding-model-orchestrator)", lock_path,
        )
        return 1
    lock_file.truncate(0)
    lock_file.write(f"{os.getpid()}\n")
    lock_file.flush()

    # Retention sweep (DEV-144): heartbeat rows land every 60s forever and
    # nothing else deletes from events.
    pruned = db.prune_daemon_ticks()
    if pruned:
        logger.info("pruned %d DAEMON_TICK heartbeat events (>14 days old)", pruned)

    # Sandbox pre-flight (DEV-155): a degraded sandbox used to surface as
    # one log line per test run, buried mid-spec. Say it once, at startup,
    # where an operator actually looks — and refuse outright if asked to.
    sandbox_ok, sandbox_detail = test_runner.seccomp_preflight()
    if sandbox_ok:
        logger.info("test sandbox pre-flight: %s", sandbox_detail)
    else:
        logger.warning("TEST SANDBOX DEGRADED: %s", sandbox_detail)
        if os.getenv("CODING_MODEL_REQUIRE_SECCOMP", "0") == "1":
            logger.error(
                "CODING_MODEL_REQUIRE_SECCOMP=1 — refusing to start with a "
                "degraded test sandbox")
            return 1

    # Spin up the Jira sync worker on its own thread. It shares the same
    # Database instance (SQLite WAL is thread-safe) and runs independently
    # of the main planner loop, so a Jira outage never blocks planning.
    jira_client = _build_jira_client()
    jira_sync = JiraSync(db, jira_client)
    jira_sync.start()

    flag = common._shutdown_flag
    flag.install_handlers()

    HEARTBEAT_INTERVAL = 60.0

    def _heartbeat_loop():
        # DEV-141: heartbeats used to ride the tick thread, so they went
        # silent for the entire length of a blocking agent call (single
        # calls run up to 45 min) — the liveness signal died exactly when
        # the daemon was busiest. A side thread keeps it honest; SQLite WAL
        # + thread-local connections make the cross-thread write safe.
        while not flag.set:
            try:
                db.record_event(EventKind.DAEMON_TICK,
                                payload={"poll_interval": POLL_INTERVAL})
            except Exception:
                logger.exception("heartbeat write failed")
            slept = 0.0
            while slept < HEARTBEAT_INTERVAL and not flag.set:
                time.sleep(0.5)
                slept += 0.5

    threading.Thread(target=_heartbeat_loop, name="daemon-heartbeat",
                     daemon=True).start()

    scheduler = SpecScheduler()
    logger.info("spec worker pool: %d workers", SPEC_WORKERS)

    # Say immediately what we are waiting for. A restart that logs only its
    # banner and then goes quiet looks identical to a restart with no work.
    report_open_gates(db, startup=True)
    next_gate_report = time.monotonic() + GATE_REPORT_INTERVAL

    try:
        while not flag.set:
            try:
                tick(db, scheduler)
            except Exception:
                logger.exception("tick failed; continuing")

            # Aged reminder, not per-tick: a 5s poll would drown the log.
            if time.monotonic() >= next_gate_report:
                report_open_gates(db)
                next_gate_report = time.monotonic() + GATE_REPORT_INTERVAL

            # Sleep in small chunks so SIGTERM is responsive.
            slept = 0.0
            while slept < POLL_INTERVAL and not flag.set:
                time.sleep(min(0.5, POLL_INTERVAL - slept))
                slept += 0.5
    finally:
        logger.info("waiting for in-flight spec passes (bounded grace)...")
        drained = scheduler.drain()
        logger.info("stopping jira-sync worker...")
        jira_sync.stop()
        logger.info("orchestrator daemon stopped%s",
                    "" if drained else
                    " — in-flight passes left to crash recovery")
        db.close_all()
        if not drained:
            # The pool's non-daemon worker threads are blocked inside model
            # calls and would hold the interpreter open past TimeoutStopSec,
            # eating the exact SIGKILL this path exists to avoid. Every DB
            # write is already committed (SQLite WAL); the abandoned threads
            # die with the process. Exit 0: this is a clean stop, not a
            # failure state (DEV-559).
            logging.shutdown()
            os._exit(0)

    return 0


if __name__ == "__main__":
    sys.exit(main())
