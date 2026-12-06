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

import hashlib
import logging
import json
import os
import re
import shutil
import threading
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import requests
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
    apply_edits, citations, delivery, gate_output, languages, settings, test_runner,
)
from coding_model_autonomous.retry_policy import (
    _PRESERVE_ON_RETRY,
    _clean_spec_dir_for_retry,
    _read_retry_attempts,
    choose_agent,
    _snapshot_retry,
    snapshot_phase,
    inject_difference,
    plan_attempt,
    previous_plans,
    record_attempt_plan,)
from coding_model_autonomous.parsers import (
    _strip_thinking,
    parse_implementer_response,
    ParseError,
)
from coding_model_autonomous.messages import (
    build_synthesis_message,
    build_synthesis_repair_message,
    implementer_max_tokens_for,
    spec_memory_query,
    whole_file_emission_tokens,
)
from coding_model_autonomous._http import (
    agent_event_fields,
)

from coding_model_server.daemon import common
from coding_model_server.daemon import core
from coding_model_server.daemon import budgeting
from coding_model_server.daemon import build_feedback
from coding_model_server.daemon import planning
from coding_model_server.daemon import delivery_stage
from coding_model_server.daemon import reviewer_stage
from coding_model_server.daemon import code_generation
from coding_model_server.daemon import architect_stage
from coding_model_server.daemon import build_check
from coding_model_autonomous.workspace import (
    ATTEMPT_ROLES, REFUSALS, ArtifactLedger,
    artifact_path, write_text_nofollow,
)
from coding_model_autonomous import outcome as _outcome
from coding_model_autonomous import diagnostics as _diagnostics
from coding_model_autonomous import context as _context
from coding_model_autonomous import _http
from coding_model_autonomous.context import RunnerOutage
from coding_model_autonomous.outcome import (
    Failure, FailureClass, classify_exception, classify_model_output,
    classify_test_run,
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

# DEV-632: the outage is raised by the context stage for every role; the
# daemon-side name stays for its catch sites and tests.
RunnerOutageAtImplement = RunnerOutage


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
            _run_implementer(db, spec, task, spec_dir)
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


# Every parser of compiler and test-runner output lives in diagnostics.py
# (DEV-838). The daemon keeps its old names for them, because its call sites
# and the tests use those names.
_attributed_diagnostics = _diagnostics.attributed_diagnostics
# Compiler warnings as signal (DEV-547).
_BUILD_WARNING_RE = _diagnostics.BUILD_WARNING_RE
_WARNING_DIAG_ID_RE = _diagnostics.WARNING_DIAG_ID_RE
_BLOCKING_WARNING_RES = _diagnostics.BLOCKING_WARNING_RES
_short_diagnostic_path = _diagnostics.short_diagnostic_path
_parse_build_warnings = _diagnostics.parse_build_warnings
_blocking_build_warnings = _diagnostics.blocking_build_warnings
# The build verdict: failed, completed, crashed, inconclusive.
_BUILD_FAILURE_RES = _diagnostics.BUILD_FAILURE_RES
_ATTRIBUTED_ERROR_RE = _diagnostics.ATTRIBUTED_ERROR_RE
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


def _run_implementer(db: Database, spec: Spec, task, spec_dir) -> None:  # noqa: C901
    # Wipe artifacts from earlier retries so the new implementer starts
    # from a clean slate. No-op on retry-0.
    _clean_spec_dir_for_retry(spec_dir, task.retry_count)

    spec_md = (spec_dir / spec.source_md_path).read_text()
    design_path = spec_dir / "design.md"
    design_md = design_path.read_text() if design_path.exists() else ""

    # Pull operator clarifications from plan.yaml so we can prepend them to
    # the implementer's user message. Belt-and-braces with the planner-side
    # `clarifications:` YAML embedding: even if the planner is sloppy or the
    # implementer skips that section of the plan, the orchestrator-supplied
    # list still lands at the top of the prompt with hard-requirement framing.
    plan_dict = core._load_plan(spec)
    raw_clar = plan_dict.get("clarifications")
    clarifications: list[str] = (
        [str(c) for c in raw_clar if c] if isinstance(raw_clar, list) else []
    )

    # On retry, include rejection notes from the most recent code_review gate.
    rejection_notes = None
    if task.retry_count > 0:
        prev_gates = db.list_gates_for_spec(spec.id, GateType.CODE_REVIEW)
        for g in reversed(prev_gates):
            if g.status == GateStatus.REJECTED and g.reviewer_notes:
                rejection_notes = g.reviewer_notes
                break

    # Pick the implementer (retry_policy.choose_agent has the order and the
    # two later steps that may still move the dispatch).
    choice = choose_agent(
        db, spec.id, task, spec_dir,
        default_agent=settings.role_to_agent("implementer"),
        completion_tokens=implementer_max_tokens_for(design_md),
        window_of=budgeting._agent_ctx_limit, reserve_of=budgeting._agent_reasoning_reserve)
    chosen_agent, assignment = choice.agent, choice.assignment

    # DEV-631: what will differ from the failed attempt? Recorded before the
    # call, with the rationale; a plan identical to an earlier attempt's on
    # every lever gets the one difference this loop owns — the next agent.
    try:
        plan = plan_attempt(
            db, spec.id, task, role="implementer", agent=chosen_agent,
            feedback=rejection_notes,
            prompt_inputs=(design_md, "\n".join(clarifications)),
            strategy=plan_dict.get("test_strategy"), assignment=assignment)
        prior_plans = previous_plans(db, spec.id, task.id)
        injected = inject_difference(plan, prior_plans)
        if injected is not None:
            logger.warning(
                "spec %s: attempt %d would repeat an earlier attempt on every "
                "lever (agent %r, same prompt, feedback, temperature and "
                "environment) — injecting a difference: agent %r → %r "
                "(DEV-631)", spec.id, task.retry_count, chosen_agent,
                chosen_agent, injected.agent)
            plan, chosen_agent = injected, injected.agent
        planned = record_attempt_plan(db, spec.id, task, plan, prior_plans)
        if planned["identical_to"] is not None or (
                task.retry_count > 0 and not planned["changed"]):
            logger.warning("spec %s: attempt %d — %s (DEV-631)", spec.id,
                           task.retry_count, planned["rationale"])
        else:
            logger.info("spec %s: attempt %d planned — %s", spec.id,
                        task.retry_count, planned["rationale"])
    except Exception as exc:
        # Instrumentation: decides nothing but the injection above, which
        # is then simply not offered. Say so by name (DEV-630).
        logger.warning("spec %s: attempt plan not recorded (%s: %s) — the "
                       "DEV-631 identical-dispatch check is NOT armed for "
                       "attempt %d", spec.id, type(exc).__name__, exc,
                       task.retry_count)
    if chosen_agent and chosen_agent != task.agent:
        if task.retry_count == 0:
            logger.info("spec %s: architect recommendation overrides implementer agent: %r → %r",
                        spec.id, task.agent, chosen_agent)
        else:
            logger.info("spec %s: rotation pick (retry=%d): %r → %r",
                        spec.id, task.retry_count, task.agent, chosen_agent)
        db.update_task_agent(task.id, chosen_agent)

    # Generate the implementation — either as one call (small designs) or
    # file-by-file via a manifest (large designs). Both return an
    # ImplementerResult (list of files) or a ParseError handled identically below.
    # One attempt spans 1 call (single-call mode) or 1 + N (manifest mode);
    # the tally sums them so this event answers "what did this attempt cost"
    # with a single number per axis (DEV-528).
    tally: dict = {}
    try:
        result = code_generation._generate_implementation(
            db, spec, task, spec_dir, spec_md, design_md,
            chosen_agent, clarifications, rejection_notes, tally=tally,
        )
    except RunnerOutageAtImplement as e:
        # DEV-620: fetch failed transport-level before any model call —
        # park at zero cost instead of implementing blind.
        build_check._requeue_implement_for_runner_outage(db, spec, task, str(e))
        return
    except requests.HTTPError as e:
        # DEV-624 / DEV-629: the server refusing the request is transport
        # shaping, never a verdict on code that was never generated. A 413
        # rotates to a larger window; a 5xx re-dispatches. No charge.
        core._dispose(db, spec, task, classify_exception(e, role="implementer"))
        return

    db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id,
                    payload={"role": "implementer",
                             "result_kind": type(result).__name__,
                             "retry": task.retry_count,
                             # The tally reports the agent the calls actually
                             # went to; fall back to the rotation pick when no
                             # call reported one (every call raised).
                             "agent": chosen_agent or task.agent,
                             **agent_event_fields(tally),
                             # DEV-638: per-tier counts + the non-exact applies.
                             **_edit_apply_event_fields(result)})

    # DEV-637: keep the raw response and its apply outcome for EVERY attempt,
    # before any routing decision below can discard it. Name the agent the
    # call actually went to (run 23's header said fast_implementer after the
    # DEV-624 fit check had escalated the dispatch to deep_implementer).
    _persist_implementer_response(
        spec_dir, task,
        agent_event_fields(tally).get("agent") or chosen_agent or task.agent,
        result, tally)

    if isinstance(result, ParseError):
        logger.error("spec %s: implementer response unparseable: %s",
                     spec.id, result.reason)
        # DEV-629 / DEV-623 / DEV-507: a truncated or empty completion was
        # never an answer — requeue on a different agent without charging.
        # Real output that does not parse is a verdict against the budget,
        # and at exhaustion it reaches synthesis like every other verdict.
        failure = classify_model_output(
            result.raw, tally, role="implementer", parse_reason=result.reason,
            strip_thinking=_strip_thinking)
        assert failure is not None
        failure.feedback = (
            f"Previous implementer response was unparseable: {result.reason}. "
            f"Re-emit ALL files. Each one must be wrapped in a complete "
            f"<<<FILE: path>>> ... <<<END_FILE>>> block — exactly three "
            f"angle brackets on every opening and closing marker. Do not "
            f"use markdown code fences, headings, or any other format for "
            f"file contents; the daemon parses ONLY the marker-delimited "
            f"blocks."
        )
        core._dispose(db, spec, task, failure)
        return

    # Surface duplicate-path collisions as a diagnostic event so the
    # dashboard timeline (and any "why does this file have unexpected
    # content" investigation) can see that the model emitted the same
    # path twice. The parser already deduped via last-write-wins.
    if result.duplicate_paths:
        common._anomaly(db, spec, task, "implementer", anomaly="duplicate_file_paths",
                 paths=result.duplicate_paths, retry=task.retry_count)
    # DEV-946: the same for marker lines the parser could not pair up, so a
    # file that comes out short or missing can be traced to the marker.
    if result.marker_anomalies:
        common._anomaly(db, spec, task, "implementer", anomaly="file_marker_anomalies",
                 notes=result.marker_anomalies, retry=task.retry_count)

    # DEV-581: a diff-based-edit response whose SEARCH anchor could not be
    # applied (not found / ambiguous / no base file). NOTHING was written yet —
    # route the whole attempt back to the implementer with a precise diagnostic,
    # exactly like a build failure, rather than silently overwriting, dropping or
    # partially applying a file. Empty on every whole-file (flag-off) attempt.
    if getattr(result, "apply_errors", None):
        if tally.get("truncated"):
            # DEV-623: a length-cut edit response degenerates into garbage
            # anchors; that is a harness budget failure, not a verdict.
            core._dispose(db, spec, task, Failure(
                FailureClass.TRUNCATED, "implementer", "model_call",
                f"finish_reason=length at max_tokens={tally.get('max_tokens', '?')} "
                f"(agent={tally.get('agent', '?')}); {len(result.apply_errors)} "
                f"edit block(s) then failed to apply", rotate=True,
                extra={"agent": tally.get("agent"),
                       "max_tokens": tally.get("max_tokens")}))
            return
        _route_unappliable_edits(db, spec, task, result.apply_errors,
                                 failures=getattr(result, "apply_failures", None))
        return

    # Deterministically fix boilerplate the reviewer checks — unpinned deps,
    # and a Swift file missing `import Foundation` — so the most mechanical
    # FAILs never depend on the model getting them right. See
    # normalize_boilerplate (#3, DEV-540).
    # Fetched once and reused: the boilerplate/collision normalization below
    # and the DEV-512 Swift pre-check both need the protected scaffold, and it
    # costs a runner-side git read.
    protected_files = planning._protected_files_soft(db, spec, spec_md, role="implementer")
    result.files = build_check._normalize_generated_files(
        db, spec, task, result.files, "implementer",
        protected_files=protected_files)

    # Write all files through the ledger (DEV-642): what comes back is what
    # landed, at its final path — the set the build check will certify.
    result.files, write_outcomes = core._write_role_files(
        db, spec, task, spec_dir, result.files, role="implementer")

    # Every manifest-declared file must actually be in the workspace now — a
    # dropped one dooms the test loop to ERR_MODULE_NOT_FOUND forever
    # (DEV-106). Restore what the snapshots have; flag the rest loudly.
    restored, still_missing = code_generation._verify_manifest_workspace(db, spec, task, spec_dir)

    # DEV-645: single-call mode's equivalent of the check above. Placed with
    # it, after the write so the ledger still records what this attempt did
    # produce (an incomplete attempt's good half is worth having in the
    # synthesis corpus — run 26's merge recovered from six of them), and
    # before the build check, which cannot say anything useful about a
    # workspace that is missing a file the plan promised.
    #
    # DEV-677: but first, what a targeted retry was TOLD to leave alone. The
    # retry prompt says "leave every file you are not changing untouched"
    # while the workspace was wiped for the retry, so on run 32 a test file
    # the feedback never cited — correct and untouched since attempt 0 — was
    # charged as a missing output. Uncited planned files come forward from
    # the previous attempt's snapshot before anything is judged missing.
    carried = _carry_forward_uncited_outputs(db, spec, task, spec_dir,
                                             rejection_notes)
    if carried:
        result.files = list(result.files) + carried
    missing_planned = _missing_planned_outputs(spec, spec_dir)
    if missing_planned and tally.get("truncated"):
        # DEV-691: the outputs are missing because OUR budget cut the response
        # off, not because the model chose not to emit them. DEV-623 closed
        # this on the unappliable-edits path above; DEV-645's check was added
        # later, runs before the build check, and never consulted the flag —
        # so a newer guard reopened the hole on a different path. Run 38's
        # retry 2 was charged parse_failure in the same second the daemon
        # logged "output truncated at max_tokens=32000".
        #
        # TRUNCATED is a no-verdict: requeue, rotate, charge nothing. The
        # missing paths ride along as context, never as the verdict.
        # AUTONOMOUS_NO_VERDICT_CAP still bounds a model that truncates
        # forever, so this cannot loop.
        logger.warning(
            "spec %s: attempt produced %d of %d planned implement output(s), "
            "but the response was TRUNCATED at max_tokens=%s (agent=%s) — "
            "no-verdict, not charged (DEV-691); missing %s",
            spec.id, len(core._planned_implement_outputs(spec)) - len(missing_planned),
            len(core._planned_implement_outputs(spec)), tally.get("max_tokens", "?"),
            tally.get("agent", "?"), ", ".join(missing_planned))
        core._dispose(db, spec, task, Failure(
            FailureClass.TRUNCATED, "implementer", "model_call",
            f"finish_reason=length at max_tokens={tally.get('max_tokens', '?')} "
            f"(agent={tally.get('agent', '?')}); "
            f"{len(missing_planned)} planned output(s) were cut off: "
            + ", ".join(missing_planned), rotate=True,
            extra={"agent": tally.get("agent"),
                   "max_tokens": tally.get("max_tokens"),
                   "missing": missing_planned}))
        return
    if missing_planned:
        # Not truncated: the model finished and chose not to emit them. That
        # is a verdict on real output, which is exactly what DEV-645 is for.
        _route_missing_planned_outputs(db, spec, task, spec_md, missing_planned,
                                       result.marker_anomalies)
        return

    check = build_check._pre_gate_build_check(db, spec, task, spec_dir, result.files,
                                  protected_files)
    if check.requeued:
        return
    build_reason, build_output, build_passed = (check.reason, check.output,
                                                check.passed)
    build_framework, blocking_warnings = check.framework, check.blocking_warnings
    test_split, ts_for_build = check.split, check.strategy

    # DEV-675: a repository test that passes at base_ref and fails on this
    # attempt is a verdict on the attempt — it broke behaviour that was
    # working — not a question for a reviewer. Run 32 reverted DEV-672 and
    # reached the gate "compiled and the suite passed" on eight new tests.
    if (build_passed is False and build_reason is None
            and test_split is not None and test_split.existing_failed_ids):
        _route_existing_test_regression(db, spec, task, spec_dir, build_output,
                                        build_framework, test_split)
        return

    if build_reason is not None or blocking_warnings:
        # DEV-629 / DEV-626: a sandbox that cannot import the repository's
        # own package judged nothing — requeue without charging.
        if build_reason is not None:
            provisioning = classify_test_run(
                build_output, role="implementer", passed=False,
                build_reason=build_reason, unreachable=False,
                packages=core._repo_packages_for_spec(spec))
            if provisioning is not None and \
                    provisioning.cls is FailureClass.SANDBOX_PROVISIONING:
                core._dispose(db, spec, task, provisioning)
                return
        # Straight back to the implementer with the compiler's own words. No
        # human gate: there is nothing here for a reviewer to decide.
        if build_reason is not None:
            ArtifactLedger.open(db, spec, spec_dir).note(
                "build_failure.txt", build_output)
            feedback = _build_failure_feedback(
                build_output, build_reason, ts_for_build["framework"],
                [p for p, _ in result.files])
        else:
            # DEV-547: compiled, but on proof the code contradicts itself.
            ArtifactLedger.open(db, spec, spec_dir).note(
                "build_warnings.txt", build_output)
            feedback = build_feedback._build_warning_feedback(blocking_warnings)
            logger.warning(
                "spec %s: build compiled but %d blocking warning(s) on "
                "generated files — rotating implementer: %s", spec.id,
                len(blocking_warnings),
                "; ".join(f"{w.located()} {w.message}"
                          for w in blocking_warnings[:3]))
        # DEV-468: when the same diagnostics survive repeated implementer
        # attempts, the implementer is not the author of the defect — the
        # design is, and it is re-read unchanged on every retry, so no number
        # of implementer attempts can converge. Send it upstream instead.
        #
        # On spec_cc7dd609 three of five attempts were spent reproducing three
        # Swift errors that were in the approved design: `mutating` on a
        # `final class`, a `static` split with no receiver, and a reference to
        # an undeclared nested type. Each retry read the design, wrote them
        # again, and failed identically.
        #
        # Not reached on the DEV-547 warning path: _persistent_diagnostics
        # reads `error:` lines, and a warning-only rejection has none, so the
        # call would always return False. Skipping it says so out loud rather
        # than relying on that coincidence. A warning that survives repeated
        # attempts is just as much a design defect, but teaching the persistence
        # detector about warnings is DEV-529's shape of work, not this ticket's.
        if build_reason is not None and _route_build_failure_to_architect(
                db, spec, task, spec_dir, feedback, build_reason):
            return

        # The budget applies here exactly as it does on the parse-failure and
        # test-failure paths. Without this check the short-circuit loops past
        # MAX_RETRIES forever — each pass costs a full generation plus a runner
        # dispatch, and the spec can never reach the synthesis escape hatch
        # that exists precisely for "every attempt failed differently".
        core._dispose(db, spec, task, Failure(
            FailureClass.BUILD_FAILURE, "implementer", "build_check",
            build_reason if build_reason is not None else
            f"{len(blocking_warnings)} blocking warning(s)",
            feedback=feedback,
            extra={"warnings": len(blocking_warnings)}))
        return

    # DEV-427: the dispatch drops off-limits files so the worktree keeps the
    # base_ref version, but the reviewer still needs telling — the implementer
    # believed it was writing them, and a silent discard is its own surprise.
    protected_touched = []
    if isinstance(ts_for_build, dict):
        protected = {str(p).strip().lstrip("./")
                     for p in (ts_for_build.get("protected_paths") or []) if p}
        protected_touched = sorted(p for p, _ in result.files if p in protected)
    protected_block = ""
    if protected_touched:
        protected_block = (
            "\n\n⚠ **OFF-LIMITS FILES MODIFIED** — the spec puts these out of "
            "bounds. Each was restored to the base revision and the "
            "implementer's version was discarded, so the suite ran against the "
            "original:\n\n"
            + "\n".join(f"- `{p}`" for p in protected_touched) + "\n"
        )
        logger.warning("spec %s: implementer modified %d protected path(s): %s",
                       spec.id, len(protected_touched),
                       ", ".join(protected_touched))

    # Create code_review gate
    # DEV-700: the spec's own wording is where a required new-test count lives.
    try:
        spec_md = (spec_dir / spec.source_md_path).read_text()
    except OSError:
        spec_md = ""
    file_list = "\n".join(f"- `{p}`" for p, _ in result.files)
    if restored:
        file_list += "\n" + "\n".join(
            f"- `{p}` (restored from a prior attempt's snapshot — not "
            f"regenerated this round)" for p in restored)
    missing_block = ""
    if still_missing:
        missing_block = (
            "\n\n⚠ **MANIFEST FILES MISSING FROM THE WORKSPACE** — the "
            "implementer never produced these declared files and no snapshot "
            "has them; tests that import them can only fail:\n\n"
            + "\n".join(f"- `{p}`" for p in still_missing) + "\n"
        )
    # DEV-478: give the reviewer the runner's own words, not just a verdict.
    # Without this the gate says "the suite has failing tests" and names none
    # of them, and the only other copy is the artifact written above.
    build_excerpt = ""
    if build_passed is False and build_output:
        build_excerpt = (
            "\n<details><summary>Build check output</summary>\n\n"
            f"```\n{reviewer_stage._extract_actionable_test_output(build_output, build_framework)}\n```\n"
            "\n</details>\n"
        )
    # DEV-638: a fuzzy or indent-relative apply landed an edit the model did
    # not transcribe exactly — right far more often than wrong, but the human
    # should look at exactly those spots.
    tolerant_block = core._tolerant_apply_block(getattr(result, "edit_applies", None))
    # DEV-642: a write the ledger refused or redirected is exactly what the
    # human must look at — the file list above only shows what landed.
    ledger_block = ArtifactLedger.outcomes_block(
        write_outcomes, "ARTIFACT WRITES REFUSED OR REDIRECTED")
    # DEV-678: the spec may have ended while this pass was in flight (an
    # operator cancel). The gate would be born cancelled (DEV-583) but the
    # task row — closed as SKIPPED by the cancel — would be flipped back to
    # BLOCKED_ON_REVIEW here. Leave the store as the cancel left it.
    ended = _outcome.spec_is_terminal(db, spec)
    if ended is not None:
        logger.info("spec %s: in-flight implementer pass discarded after %s — "
                    "no code_review gate opened (DEV-678)", spec.id, ended.value)
        return
    db.block_task_on_gate(
        spec_id=spec.id,
        task_id=task.id,
        gate_type=GateType.CODE_REVIEW,
        prompt_md=(
            f"## Code review: {spec.title}\n\n"
            f"Spec ID: `{spec.id}`\n"
            f"Retry: {task.retry_count}\n"
            f"{reviewer_stage._build_check_line(build_passed, build_output, build_framework)}"
            f"{reviewer_stage._test_delta_line(spec_dir, result.files, build_framework, spec_md)}\n"
            f"The implementer produced the following files:\n\n{file_list}\n"
            f"{missing_block}{protected_block}{tolerant_block}{ledger_block}{build_excerpt}\n"
            f"Approve to proceed to testing, or reject with notes.\n"
        ),
    )
    logger.info("spec %s: implementer done (%d files, retry=%d), "
                "code_review gate created",
                spec.id, len(result.files), task.retry_count)


def _build_failure_feedback(build_output: str, build_reason: str,
                            framework: str, artifact_paths: "list[str]") -> str:
    """The rejection note an implementer retry gets after a failed build.

    DEV-778: the located diagnostics are listed with the ONE fix each asks
    for (the same `_FIX_HINTS` table the repair round uses), so the retry is
    told what the compiler meant, not only what it said. DEV-768: the whole
    note is built from ANSI-stripped output — run 48's note headlined
    "INCOMPLETE DIAGNOSTICS — no located error" while a coloured
    `path:line:col: error:` sat in the pasted tail, because the scans ran on
    the raw text. The headline prefers the first LOCATED diagnostic over a
    bare `error: SwiftCompile … failed` line for the same reason.
    """
    clean = _diagnostics.ANSI_SGR_RE.sub("", build_output or "")
    cited = _diagnostics.located_diagnostics(clean, artifact_paths)
    headline = (f"{cited[0].located()}: error: {cited[0].message}"
                if cited else build_reason)
    actionable = reviewer_stage._extract_actionable_test_output(clean, framework)
    return (
        f"## The code does not compile\n\n"
        f"No review was performed — the build failed, so there is nothing "
        f"to review yet. First compiler diagnostic:\n\n"
        f"    {headline}\n\n"
        f"{_diagnostic_completeness_note(clean)}"
        f"{citations.render_cited_diagnostics(cited, repair=False)}"
        f"{build_feedback._reemit_instruction('Fix every diagnostic below and re-emit ALL files.')}\n\n"
        f"```\n{actionable}\n```\n"
    )


def _diagnostic_completeness_note(output: str) -> str:
    """Warn, in the failure report, that the diagnostics are incomplete.

    Without this the cascade errors read as the whole story, and both the model
    and the human draw confident conclusions from a build log whose actual
    cause was never printed.
    """
    bare = code_generation._unattributed_errors(output)
    if not bare:
        return ""
    has_located = bool(_ATTRIBUTED_ERROR_RE.search(output))
    lines = "".join(f"  - {m}\n" for m in bare)
    note = (
        "⚠ **INCOMPLETE DIAGNOSTICS** — the build reported "
        f"{len(bare)} error(s) with no file or line:\n\n{lines}\n"
    )
    if has_located:
        note += (
            "The located errors below may be *consequences* of these rather "
            "than the cause. In particular, a failed `emit-module` means the "
            "module was never produced, so every 'cannot find X in scope' in "
            "the test target follows from it and fixing the tests will not "
            "help. Look for the defect in the module's own sources.\n"
        )
    else:
        note += (
            "No located error was reported at all, so the failing file is "
            "unknown. Re-examine the sources named in the design.\n"
        )
    return note + "\n"


# DEV-468: how many consecutive implementer attempts may produce the same
# diagnostics before the failure is treated as upstream. 1 means the second
# identical build failure goes to the architect.
BUILD_FAILURE_ARCHITECT_THRESHOLD = int(
    os.getenv("AUTONOMOUS_BUILD_FAILURE_ARCHITECT_THRESHOLD", "1"))


def _edit_apply_feedback(errors: "list[str]") -> str:
    """Implementer-facing note for edit blocks that would not apply (DEV-581)."""
    listed = "\n".join(f"- {e}" for e in errors)
    return (
        "## Your edits could not be applied\n\n"
        "Nothing was written. Each anchored edit is applied only when its SEARCH "
        "block matches the CURRENT file content EXACTLY ONCE — byte-for-byte, "
        "including indentation and blank lines. These did not:\n\n"
        f"{listed}\n\n"
        "Re-copy the exact lines from the file shown under \"Current contents of "
        "files you must modify\" into each SEARCH block, or widen the block with "
        "more surrounding lines until it is unique. Re-emit the corrected "
        "SEARCH/REPLACE edit blocks for these files; leave every other file "
        "exactly as it is. A path marked NEW above (see \"## File modes — "
        "MANDATORY\" in your task) must be emitted as ONE complete "
        "<<<FILE: path>>> ... <<<END_FILE>>> block — never as edit blocks."
    )


def _edit_apply_event_fields(result) -> dict:
    """Event-payload fields for how an attempt's edit blocks landed (DEV-638):
    ``edit_tiers`` counts per tier, ``edit_applies_nonexact`` lists the rest.
    Empty on whole-file attempts, so their payloads are unchanged."""
    applies = getattr(result, "edit_applies", None) or []
    if not applies:
        return {}
    tiers: dict[str, int] = {}
    for a in applies:
        tier = str(a.get("tier") or "?")
        tiers[tier] = tiers.get(tier, 0) + 1
    return {"edit_tiers": tiers,
            "edit_applies_nonexact": [a for a in applies
                                      if a.get("tier") != apply_edits.TIER_EXACT]}


_IMPLEMENTER_RESPONSE_FILE = "implementer_response.md"
_RAW_RESPONSE_DELIMITER = "----- BEGIN RAW RESPONSE (verbatim) -----"


def _persist_implementer_response(spec_dir: Path, task, agent: str, result,
                                  tally: "dict | None" = None) -> None:
    """Keep the implementer's raw response and its apply outcome on disk (DEV-637).

    Written to ``implementer_response.md`` in the spec workspace for EVERY
    attempt — parsed, unparseable, applied or refused — before any routing
    decision. The next attempt's ``_clean_spec_dir_for_retry`` snapshots it
    into ``retry_history/retry_<N>/`` alongside that attempt's artifacts and
    wipes the live copy, so each attempt's response lands next to its own
    output; the final attempt's stays at the workspace root. Synthesis skips
    the file by name (retry_policy._read_retry_attempts) — it is evidence,
    not merge input — and delivery ships only CODE artifacts, so it can
    never reach a branch.

    Why: run 21 spent six rotations on SEARCH anchors that did not match, and
    nothing retained the text — the event kept one line per error and the
    snapshot kept no code — so the misses could not be classified after the
    fact. Never raises out of the daemon loop.
    """
    try:
        lines = [f"# Implementer response — attempt {task.retry_count}", "",
                 f"- agent: {agent}",
                 f"- result: {type(result).__name__}"]
        for key in ("prompt_tokens", "completion_tokens", "truncated"):
            if tally and key in tally:
                lines.append(f"- {key}: {tally[key]}")
        if isinstance(result, ParseError):
            lines.append(f"- parse_error: {result.reason}")
        else:
            paths = [p for p, _ in (getattr(result, "files", None) or [])]
            lines.append(f"- files: {len(paths)}"
                         + (" — " + ", ".join(paths) if paths else ""))
            errors = list(getattr(result, "apply_errors", None) or [])
            failures = list(getattr(result, "apply_failures", None) or [])
            lines.append(f"- apply_errors: {len(errors)}")
            applies = list(getattr(result, "edit_applies", None) or [])
            if applies:
                lines += ["", "## Applied edits", ""]
                for a in applies:
                    row = (f"- `{a.get('path')}` block #{a.get('block')}: "
                           f"{a.get('tier')}")
                    if a.get("tier") == apply_edits.TIER_FUZZY:
                        row += f" (similarity {float(a.get('ratio') or 0):.2f})"
                    if a.get("line"):
                        row += f" at line {a['line']}"
                    lines.append(row)
            if errors:
                lines += ["", "## Apply failures", ""]
                for i, err in enumerate(errors):
                    f = failures[i] if i < len(failures) else {}
                    lines += [f"### {i + 1}. `{f.get('path') or '?'}` "
                              f"block #{f.get('block', 0)} — "
                              f"{f.get('reason') or 'unknown'}", "", err, ""]
                    search = f.get("search") or ""
                    if search:
                        lines += [f"SEARCH (complete, "
                                  f"{len(search.splitlines())} line(s)):",
                                  "", search.rstrip("\n"), ""]
        raw = getattr(result, "raw", None) or ""
        lines += ["", f"## Raw response ({len(raw)} chars)", "",
                  _RAW_RESPONSE_DELIMITER, raw]
        (spec_dir / _IMPLEMENTER_RESPONSE_FILE).write_text("\n".join(lines))
    except Exception:
        logger.warning("spec dir %s: could not persist the implementer "
                       "response", spec_dir, exc_info=True)


def _route_unappliable_edits(db: Database, spec: Spec, task,
                             errors: "list[str]",
                             failures: "list[dict] | None" = None) -> None:
    """Unappliable diff-based edits are a verdict (DEV-581): the anchors the
    model transcribed do not match. Record the DEV-637 evidence — every
    failed block with its COMPLETE SEARCH text — then hand the verdict to
    dispose, which charges the budget, rotates, and at exhaustion reaches
    synthesis like every other verdict.
    """
    feedback = _edit_apply_feedback(errors)
    logger.warning("spec %s: %d edit block(s) did not apply — rotating "
                   "implementer without a human gate: %s", spec.id, len(errors),
                   "; ".join(e.splitlines()[0] for e in errors[:3]))
    payload = {"role": "implementer", "model_call": False,
               "anomaly": "unappliable_edits",
               "errors": [e.splitlines()[0] for e in errors[:8]],
               "retry": task.retry_count}
    if failures:
        payload["errors_full"] = [
            {"path": f.get("path", ""), "block": f.get("block", 0),
             "reason": f.get("reason", ""), "search": f.get("search", "")}
            for f in failures[:8]]
    db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id,
                    payload=payload)
    core._dispose(db, spec, task, Failure(
        FailureClass.UNAPPLIABLE_EDITS, "implementer", "apply",
        "; ".join(e.splitlines()[0] for e in errors[:3]), feedback=feedback,
        extra={"blocks": len(errors)}))


def _carry_forward_uncited_outputs(db: Database, spec: Spec, task, spec_dir,
                                   rejection_notes: "str | None"
                                   ) -> "list[tuple[str, str]]":
    """Planned implement outputs a retry was told to leave alone, restored
    from the previous attempt (DEV-677). Returns the ``(path, content)``
    pairs that came forward.

    The retry contract has two halves that used to contradict each other
    from the model's side. The prompt (DEV-539's targeted regeneration, the
    edit-mode task line, `_reemit_instruction`) says: fix the files the
    feedback cites, leave every other file untouched. The workspace, though,
    is wiped for every retry (`_clean_spec_dir_for_retry`), so "untouched"
    meant "gone", and DEV-645's planned-output check then charged the model
    for the file it had been told not to emit. Run 32 lost retries 2 and 4
    to exactly this, and the feedback it produced ("re-emit all files")
    pushed retry 3 into a 32,000-token truncation.

    A planned output is missing only when it exists NOWHERE, or when the
    feedback cited it for regeneration and the retry did not re-emit it. The
    cited set is the same positional/fenced/prose ladder manifest mode uses
    (`_cite_paths`); the source is the newest snapshot that has the file
    (the previous attempt's workspace, which already includes anything IT
    carried forward). The write goes through the ledger's `restore` so the
    row says where the bytes came from. Manifest mode keeps its own DEV-106
    restore; attempt 0 has nothing to carry.
    """
    if task.retry_count == 0 or (spec_dir / "manifest.json").is_file():
        return []
    planned = core._planned_implement_outputs(spec)
    absent = [p for p in planned if not (spec_dir / p).is_file()]
    if not absent:
        return []
    cited = build_feedback._parse_cited_paths(rejection_notes or "", planned)
    carried: "list[tuple[str, str]]" = []
    unrecoverable: "list[str]" = []
    for rel in absent:
        if rel in cited:
            continue   # asked for, not produced — DEV-645's verdict stands
        content = core._newest_snapshot_content(spec_dir, rel)
        if content is None:
            unrecoverable.append(rel)
            continue
        ArtifactLedger.open(db, spec, spec_dir).restore(
            rel, content, role="implementer", task_id=task.id,
            retry=task.retry_count)
        carried.append((rel, content))
    if carried:
        logger.info("spec %s: retry %d — %d planned output(s) the feedback did "
                    "not cite carried forward from the previous attempt: %s "
                    "(DEV-677)", spec.id, task.retry_count, len(carried),
                    ", ".join(p for p, _ in carried))
        common._anomaly(db, spec, task, "implementer", anomaly="outputs_carried_forward",
                 carried=[p for p, _ in carried], cited=sorted(cited),
                 unrecoverable=unrecoverable, retry=task.retry_count)
    return carried


def _missing_planned_outputs(spec: Spec, spec_dir) -> "list[str]":
    """Planned implement outputs the workspace does not actually have (DEV-645).

    Manifest mode already verifies its own declared set and can restore a
    dropped file from a snapshot (`_verify_manifest_workspace`, DEV-106); it
    detects its applicability by the presence of manifest.json, and this check
    steps aside on the same signal so manifest runs keep exactly their current
    behaviour. Single-call mode had no equivalent: run 25's attempt 0 emitted
    the test file and no edit at all for the module, and run 26's attempts 2-5
    each produced one of the two planned files.

    Existence on disk is the test, not the response's path list: a path that
    the ledger refused, or that landed renamed after a collision, is missing
    from the workspace whatever the model said it produced — and the workspace
    is what the build check and the reviewer will see.
    """
    if (spec_dir / "manifest.json").is_file():
        return []
    return [p for p in core._planned_implement_outputs(spec)
            if not (spec_dir / p).is_file()]


def _route_missing_planned_outputs(db: Database, spec: Spec, task,
                                   spec_md: str, missing: "list[str]",
                                   marker_anomalies: "list[str] | None" = None,
                                   ) -> None:
    """An incomplete attempt is a verdict on real output, charged and rotated.

    Never a no-verdict: the model answered, the answer is just short. What it
    must NOT be is what it was — scored downstream as whatever the missing file
    happens to break. Run 25 surfaced it as behaviour failures against an
    unmodified module; run 26 surfaced it as nothing at all, because with no
    test file pytest collected zero tests, the build check reported
    "inconclusive" and a module that did not even parse reached a human gate
    labelled "implementer done". Deciding it here, before the build check, also
    saves that dispatch — on a Swift spec a ~300s Mac round-trip.
    """
    # The context stage already holds the repository state, so this costs no
    # runner call: a path that reads at base_ref needs edit blocks, one that
    # does not needs a whole-file block. Saying the wrong one is how run 21
    # spent five rotations aiming SEARCH/REPLACE at files that did not exist.
    planned = core._planned_implement_outputs(spec)
    try:
        view = planning._spec_context(db, spec, spec_md, role="implementer").select(
            "implementer", planned=planned)
        existing = set(view.existing_by_path)
        unknown = set(view.unknown_files)
    except Exception as exc:  # a fetch problem must not mask the verdict
        # DEV-630: ...and must not turn every existing file into a creation
        # either. Nothing is known about any planned path; say so, and
        # tell the model neither EXISTS nor NEW for any of them.
        logger.warning("spec %s: could not read the repository state for "
                       "the missing-output feedback (%s) — every planned "
                       "file is UNKNOWN; the DEV-638 file-mode guidance is "
                       "NOT armed for this retry (DEV-630)", spec.id, exc)
        existing, unknown = set(), set(planned)
    edit_mode = settings.DIFF_BASED_EDITS

    lines = [f"Your response is missing {len(missing)} of the {len(planned)} "
             f"file(s) the approved plan's implement phase declares. Nothing "
             f"else about the attempt is judged until every planned file is "
             f"present.\n"]
    for path in missing:
        if path in existing and edit_mode:
            # Not "was shown to you": the budget may have dropped it from
            # the prompt (DEV-648), and feedback that asserts what the model
            # saw has to be true or it teaches the wrong lesson.
            lines.append(
                f"- `{path}` — EXISTS in the repository at base_ref. Emit "
                f"anchored SEARCH/REPLACE edit blocks under a `### {path}` "
                f"header, anchored on its current content. An empty edit set "
                f"for a file the plan declares modified is not \"no changes "
                f"needed\".")
        elif path in existing:
            lines.append(
                f"- `{path}` — EXISTS in the repository at base_ref. "
                f"Re-emit it whole as a complete `<<<FILE: {path}>>> ... "
                f"<<<END_FILE>>>` block, preserving every declaration you were "
                f"not asked to change.")
        elif path in unknown:
            # DEV-630: the repository read for this path failed, so it is
            # not known whether it exists. "NEW — EMIT WHOLE" here aimed a
            # retry at re-inventing a file that may be 147K lines.
            lines.append(
                f"- `{path}` — could NOT be read from the repository at "
                f"base_ref, so it is not known whether it already exists. "
                f"Emit your complete attempt for it; never anchor "
                f"SEARCH/REPLACE blocks on content you have not been shown.")
        else:
            lines.append(
                f"- `{path}` — is a NEW file. Emit it whole as a complete "
                f"`<<<FILE: {path}>>> ... <<<END_FILE>>>` block; never "
                f"SEARCH/REPLACE blocks, there is no content to search.")
    # DEV-946: a file can be missing because a marker line cut or swallowed it,
    # and "you did not emit it" then points the retry at the wrong fix.
    if marker_anomalies:
        lines.append(
            "\nThe FILE/END_FILE marker lines in your response did not pair "
            "up, so a file above may have been emitted and then lost at a "
            "marker:")
        lines.extend(f"- {note}" for note in marker_anomalies)
        lines.append(
            "A FILE or END_FILE marker delimits a block only when it is alone "
            "on its line, and every FILE line needs its own END_FILE line. "
            "Where a file's content must show a marker line of its own, indent "
            "it or build the string from parts.")
    # DEV-677: the sentence and the check now agree. A file listed above
    # exists nowhere, or the feedback cited it and this attempt did not
    # re-emit it; planned files the feedback did not cite come forward from
    # the previous attempt on their own.
    lines.append("\nEmit every file listed above. A file the feedback did not "
                 "cite is carried forward from your previous attempt by the "
                 "daemon; a file listed here exists nowhere, or was cited for "
                 "regeneration and not re-emitted.")

    logger.error("spec %s: attempt produced %d of %d planned implement "
                 "output(s) — missing %s; charging the implementer without a "
                 "build check (DEV-645)", spec.id, len(planned) - len(missing),
                 len(planned), ", ".join(missing))
    common._anomaly(db, spec, task, "implementer", anomaly="missing_planned_outputs",
             missing=missing, planned=planned, retry=task.retry_count)
    core._dispose(db, spec, task, Failure(
        FailureClass.PARSE_FAILURE, "implementer", "parse",
        f"{len(missing)} planned implement output(s) not produced: "
        + ", ".join(missing),
        feedback="\n".join(lines), extra={"missing": missing}))


def _route_existing_test_regression(db: Database, spec: Spec, task, spec_dir,
                                    build_output: str, framework: str,
                                    split: "test_runner.TestSplit") -> None:
    """An attempt that reds a repository test which passes at base_ref broke
    behaviour the repository already relies on (DEV-675). Charged as a
    TESTS_FAILED verdict with the failing test ids named, before any human
    gate — the reviewer has nothing to decide about a regression the
    repository's own suite has already decided.
    """
    overlay = test_runner._REPO_OVERLAY_DIR + "/"
    ids = split.existing_failed_ids
    named = [i.split(overlay, 1)[-1] if overlay in i else i for i in ids]
    ArtifactLedger.open(db, spec, spec_dir).note(
        "existing_test_failures.txt", build_output)
    listed = "\n".join(f"- `{i}`" for i in named[:20])
    if len(named) > 20:
        listed += f"\n- … and {len(named) - 20} more"
    feedback = (
        "## Your change broke existing tests\n\n"
        f"{len(ids)} test(s) that already exist in the repository and pass at "
        f"base_ref fail on this attempt ({split.existing_passed} other existing "
        f"test(s) passed; {split.new_passed} of {split.new_total} of the spec's "
        f"own tests passed). These tests pin behaviour the repository relies "
        f"on, so the attempt reverted or altered something that was working. "
        f"Restore that behaviour while keeping the planned change. Do NOT edit "
        f"or delete the failing tests — they are not yours to change.\n\n"
        f"{listed}\n\n"
        f"```\n{reviewer_stage._extract_actionable_test_output(build_output, framework)}\n```\n"
    )
    logger.error("spec %s: attempt broke %d existing repository test(s) — %s; "
                 "charging the implementer (DEV-675)", spec.id, len(ids),
                 ", ".join(named[:5]) + (" …" if len(named) > 5 else ""))
    core._dispose(db, spec, task, Failure(
        FailureClass.TESTS_FAILED, "implementer", "tests",
        f"{len(ids)} existing test(s) failed: "
        + ", ".join(named[:3]) + (" …" if len(named) > 3 else ""),
        feedback=feedback, phase="pre_gate_build_check",
        extra={"existing_failed": named[:20],
               "existing_passed": split.existing_passed,
               "new_passed": split.new_passed, "new_total": split.new_total}))


def _route_build_failure_to_architect(db: Database, spec: Spec, task, spec_dir,
                                      feedback: str, build_reason: str) -> bool:
    """Send a recurring build failure to the architect. True if it was routed.

    "Retry the implementer" is the wrong response when the implementer is
    faithfully writing what the design told it to. The design is re-read
    unchanged on every attempt, so those errors cannot self-correct — they
    just consume the budget.

    Bounded on both sides: the architect must exist and still be within
    MAX_RETRIES, and the implementer's own budget is left untouched, since
    this attempt was not its fault.
    """
    persistent = build_feedback._persistent_diagnostics(
        db, spec.id, feedback, lookback=BUILD_FAILURE_ARCHITECT_THRESHOLD)
    if not persistent:
        return False

    architects = db.list_tasks_for_spec_by_role(spec.id, "architect")
    architect = architects[0] if architects else None
    if architect is None:
        return False
    if architect.retry_count >= settings.MAX_RETRIES:
        logger.warning("spec %s: %d diagnostic(s) persist but the architect is "
                       "out of revisions (%d/%d) — continuing with the "
                       "implementer", spec.id, len(persistent),
                       architect.retry_count, settings.MAX_RETRIES)
        return False

    survived = "\n".join(f"  - {m}" for m in sorted(persistent))
    note = (
        "## The design cannot be built as written\n\n"
        f"These diagnostics have survived {BUILD_FAILURE_ARCHITECT_THRESHOLD + 1} "
        f"consecutive implementer attempts, across more than one agent, through "
        f"full regeneration of every file:\n\n{survived}\n\n"
        "That is not an implementation slip. The implementer is writing what "
        "this design specifies, and the design is re-read unchanged on every "
        "attempt, so retrying it cannot help.\n\n"
        f"First diagnostic this round:\n\n    {build_reason}\n\n"
        "Revise the design so the code it describes can actually compile in "
        "the target language. Check every type signature, access level and "
        "member reference in the document against the language's rules. Change "
        "only what the diagnostics require — the behavioural invariants in this "
        "design have already been reviewed and approved.\n\n"
        f"{feedback}"
    )
    try:
        (spec_dir / "design_review_feedback.md").write_text(note)
    except OSError as e:
        logger.warning("spec %s: could not persist build-failure feedback for "
                       "the architect: %s", spec.id, e)
        return False

    common._anomaly(db, spec, task, "implementer", routed_to="architect",
             reason="persistent_build_diagnostics", persistent=sorted(persistent)[:8],
             diagnostic=build_reason[:200])
    db.increment_task_retry(architect.id)
    db.update_task_status(architect.id, TaskStatus.PENDING)
    # DEV-652: the AGENT_RAN row above says where the work was routed; this
    # says the architect was CHARGED for it. Only the second is in the stream
    # the rotation and the taxonomy read, and only the second makes "these
    # diagnostics are invariant across attempts" legible after the fact —
    # which is exactly the judgement DEV-631 has to make.
    _outcome.record_local_charge(
        db, spec, db.get_task(architect.id), _outcome.Failure(
            _outcome.FailureClass.BUILD_FAILURE, "architect", "build_check",
            f"{len(persistent)} diagnostic(s) survived "
            f"{BUILD_FAILURE_ARCHITECT_THRESHOLD + 1} attempts: "
            f"{sorted(persistent)[0][:200]}",
            phase="persistent_build_diagnostics"),
        f"routed from the implementer; {len(persistent)} persistent")
    # The implementer re-runs after the new design; its budget is untouched.
    db.update_task_status(task.id, TaskStatus.PENDING)
    logger.warning("spec %s: %d diagnostic(s) survived %d consecutive attempts "
                   "— returning to the architect (revision %d/%d) instead of "
                   "retrying the implementer: %s", spec.id, len(persistent),
                   BUILD_FAILURE_ARCHITECT_THRESHOLD + 1,
                   architect.retry_count + 1, settings.MAX_RETRIES,
                   sorted(persistent)[0][:90])
    return True


# Synthesis has its own roster entry (DEV-900), today on the same model as
# deep_reviewer, so a reviewer repoint cannot change it by accident.
_SYNTHESIS_AGENT = os.getenv("AUTONOMOUS_SYNTHESIS_AGENT", "synthesizer")

# A synthesized artifact failing only a small minority of tests gets ONE
# targeted repair round before the spec fails (DEV-406 — spec_96d7e07f's
# synthesis scored 15/17 and hard-failed a 2h47m run). >1.0 disables.
_SYNTHESIS_REPAIR_MIN_RATE = float(
    os.getenv("AUTONOMOUS_SYNTHESIS_REPAIR_MIN_RATE", "0.8"))


def _collect_rejection_notes(db: Database, spec_id: str) -> list[str]:
    """Human reviewer notes from rejected CODE_REVIEW gates, oldest first.

    Skips the synthetic gates the daemon answers itself (parse-failure and
    build-failure retries): their content is compiler or parser output that
    already travels with each attempt's test summary, and repeating it here
    would crowd out the human judgement this is for.
    """
    notes = []
    for gate in db.list_gates_for_spec(spec_id, GateType.CODE_REVIEW):
        if gate.status is not GateStatus.REJECTED or not gate.reviewer_notes:
            continue
        if (gate.prompt_md or "").startswith("## Automated"):
            continue
        notes.append(gate.reviewer_notes)
    return notes


def _repair_verdict(repair_passed: bool, pre_diags: list, post_diags: list,
                    new_classes: list, protected_files) -> "tuple[bool, list]":
    """Keep the synthesis repair, or roll it back? (DEV-541)

    Returns ``(improved, protected symbols the repair collided with)``.

    The count of diagnostic OCCURRENCES is the criterion, not the set of
    distinct messages: a dropped import emits many diagnostics repeating one
    message, so a deduplicated set barely moves while the build collapses.

    New diagnostic classes are reported rather than vetoed, because vetoing
    them over-rejects — a repair going 12 → 1 is obviously good even though its
    single survivor is new.

    The exception, added after run 10: a new class naming a symbol declared in
    a PROTECTED file vetoes the repair whatever the count did. Run 10's repair
    went 8 → 7 and was kept, when what it had actually done was invent a file
    redeclaring `Field` from the protected scaffold. Every one of those 7
    diagnostics was its own doing and none was reachable — the file it collided
    with is one the pipeline may not edit, so no later attempt could resolve
    it. A lower count does not make an unrecoverable build progress.
    """
    symbols: set = set()
    for path, content in (protected_files or []):
        symbols |= languages.declared_types(path, content)
    poisoned = sorted(
        {sym for sym in symbols for cls in new_classes
         if re.search(rf"\b{re.escape(sym)}\b", cls)})
    improved = repair_passed or (len(post_diags) < len(pre_diags)
                                 and not poisoned)
    return improved, poisoned


def _run_synthesis(db: Database, spec: Spec, impl_task, spec_dir: Path,  # noqa: C901
                   framework: str, framework_opts: dict) -> tuple[bool, str]:
    """settings.MAX_RETRIES escape hatch: synthesize the union of correct behaviors
    across all rotation attempts, then re-run the test phase against the
    synthesized output.

    Returns (passed, test_output): passed is True only if synthesis produced
    output and its tests passed the structural guard. Caller decides what to
    do with the verdict.
    """
    attempts = _read_retry_attempts(spec_dir)
    if not attempts:
        logger.warning("spec %s: synthesis skipped — no retry history", spec.id)
        return False, ""

    spec_md_path = spec_dir / spec.source_md_path
    design_md_path = spec_dir / "design.md"
    spec_md = spec_md_path.read_text() if spec_md_path.exists() else ""
    design_md = design_md_path.read_text() if design_md_path.exists() else ""

    # DEV-433: when the attempts were rejected at the gate rather than by a
    # failing test run, the reviewer's notes are the single most useful input
    # synthesis can have — they say which attempt got which part right, which
    # is exactly the judgement the merge needs and cannot recover from the
    # code alone.
    review_notes = _collect_rejection_notes(db, spec.id)

    logger.info("spec %s: synthesis from %d attempts (%d reviewer notes) "
                "via agent=%s", spec.id, len(attempts), len(review_notes),
                _SYNTHESIS_AGENT)

    # DEV-552: fetched once for the whole synthesis phase — the merge prompt,
    # the repair prompt, and both collision checks all use the same list.
    protected_files = planning._protected_files_soft(db, spec, spec_md, role="synthesizer")

    # DEV-553: attempts written against a design the architect has since
    # revised carry an API a reviewer already struck. Mark them rather than
    # drop them — run 10 had only ONE attempt against the final design, so
    # filtering would have left nothing to merge.
    # Digest the FILE, matching how _read_retry_attempts digests each
    # snapshot's copy — hashing the decoded-then-re-encoded string instead
    # would make every attempt look superseded the moment the file held a
    # byte that did not round-trip.
    current_design_digest = ""
    if design_md_path.is_file():
        try:
            current_design_digest = hashlib.sha1(
                design_md_path.read_bytes()).hexdigest()[:12]
        except OSError:
            pass
    stale_n = sum(1 for a in attempts
                  if a.get("design_digest")
                  and a["design_digest"] != current_design_digest)
    if stale_n:
        logger.info("spec %s: %d of %d synthesis attempts were written "
                    "against a superseded design — marked in the prompt "
                    "(DEV-553)", spec.id, stale_n, len(attempts))

    # Synthesis merges every attempt's files into one final response — the same
    # single-call emit-everything constraint as the implementer, so it gets the
    # same design-scaled budget instead of the old hardcoded 16000 (which made
    # the merge step the most truncation-prone call in the pipeline).
    synth_max_tokens = implementer_max_tokens_for(design_md)
    # DEV-572: the merge prompt grows linearly with the attempt count and the
    # server (correctly) refuses an oversized body with a 413 — which used to
    # fail the spec on a transport error 31 seconds after the last attempt.
    # A size rejection is a retry-with-less condition: shed attempts (stale-
    # design ones first per DEV-553, then oldest) until the call fits or a
    # single attempt is also refused.
    def _synthesis_prompt(corpus, reference, omitted=None):
        return build_synthesis_message(
            spec_md, design_md, corpus,
            review_notes=review_notes,
            reference_files=reference,
            current_design_digest=current_design_digest,
            omitted_reference=omitted)

    # DEV-633: shed by the sum rather than by discovering a 413. The corpus is
    # the lowest-priority section — an attempt is recoverable from the ledger,
    # the protected scaffold is not (DEV-552: synthesis is the LAST generation
    # of the run, and run 10 died here inventing a file that redeclared a type
    # it had never been shown). Within the corpus the shed order is DEV-553's:
    # superseded designs first, then oldest, so what survives is the newest
    # work against the current design.
    indexed = list(enumerate(attempts))

    def _shed_last(pair) -> tuple:
        i, att = pair
        stale = bool(current_design_digest and att.get("design_digest")
                     and att["design_digest"] != current_design_digest)
        return (stale, -i)

    # The section is allocated in KEEP order (newest against the current
    # design first) and rebuilt in prompt order below, so what the allocator
    # sheds is what DEV-553 would have shed.
    corpus = [(str(i), budgeting._attempt_chars(att))
              for i, att in sorted(indexed, key=_shed_last)]
    synth_alloc = budgeting._prompt_budget(
        spec.id, "synthesizer",
        fixed_chars=budgeting._message_chars(_synthesis_prompt([], [])),
        completion_tokens=synth_max_tokens, agent=_SYNTHESIS_AGENT,
        sections=[
            _context.Section(_context.SECTION_PROTECTED, list(protected_files or []),
                             settings.PROTECTED_FILES_MAX_CHARS),
            _context.Section("attempts", corpus,
                             settings.PRIOR_ARTIFACTS_MAX_CHARS),
        ])
    keep_idx = {int(k) for k, _ in synth_alloc.files("attempts")}
    kept = [att for i, att in indexed if i in keep_idx]
    if len(kept) < len(attempts):
        logger.warning(
            "spec %s: the synthesis corpus does not fit %r — merging %d of %d "
            "attempt(s), superseded designs shed first (DEV-633/DEV-553)",
            spec.id, synth_alloc.agent, len(kept), len(attempts))
    if not kept:
        # Every attempt shed: the merge has nothing to merge. Keep the newest
        # one so synthesis is still a repair pass rather than a blind rewrite.
        kept = attempts[-1:]
    protected_files = synth_alloc.files(_context.SECTION_PROTECTED)
    omitted_protected = synth_alloc.not_shown(_context.SECTION_PROTECTED)

    meta: dict = {}
    raw = None
    while True:
        messages = _synthesis_prompt(kept, protected_files, omitted_protected)
        meta = {}
        try:
            raw = _http.call_agent("implementer", messages, agent=_SYNTHESIS_AGENT,
                             max_tokens=synth_max_tokens, meta=meta,
                             memory_query=spec_memory_query(spec_md),  # DEV-497
                             language=core._spec_language(spec))
            break
        except Exception as exc:
            # Backstop: the allocator's chars/token estimate is a guess and
            # the admission layer is the authority. A 413 that survives the
            # budget still sheds rather than failing the merge (DEV-572).
            if "413" in str(exc) and len(kept) > 1:
                stale = [a for a in kept
                         if a.get("design_digest")
                         and a["design_digest"] != current_design_digest]
                kept.remove(stale[0] if stale else kept[0])
                logger.warning(
                    "spec %s: synthesis prompt too large (413) — retrying "
                    "with %d of %d attempt(s)", spec.id, len(kept),
                    len(attempts))
                continue
            logger.error("spec %s: synthesis call failed: %s", spec.id, exc)
            # DEV-629: the merge was never judged — not a synthesis failure.
            raise core.SynthesisNoVerdict(
                classify_exception(exc, role="synthesizer", phase="synthesis"))
    common._note_truncation(db, spec, impl_task, "synthesizer", meta, synth_max_tokens)

    result = parse_implementer_response(raw)
    if isinstance(result, ParseError):
        logger.error("spec %s: synthesis response unparseable: %s",
                     spec.id, result.reason)
        no_verdict = classify_model_output(
            raw, meta, role="synthesizer", parse_reason=result.reason,
            strip_thinking=_strip_thinking, phase="synthesis")
        if no_verdict is not None and \
                no_verdict.outcome is _outcome.Outcome.NO_VERDICT:
            raise core.SynthesisNoVerdict(no_verdict)
        return False, ""

    db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, task_id=impl_task.id,
                    payload={"role": "synthesizer",
                             "attempts": len(kept),
                             "attempts_total": len(attempts),
                             "files": len(result.files),
                             **agent_event_fields(meta)})

    # Wipe the live attempt so synthesis doesn't collide with it. Snapshot
    # first so we keep the corpus.
    _snapshot_retry(spec_dir, retry_index=len(attempts) - 1
                    if attempts and attempts[-1]["agent"] == "current"
                    else len(attempts))
    for path in spec_dir.iterdir():
        if path.name in _PRESERVE_ON_RETRY or path.name == "retry_history":
            continue
        try:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        except OSError:
            pass

    result.files = build_check._normalize_generated_files(
        db, spec, impl_task, result.files, "synthesizer",
        protected_files=protected_files)
    # DEV-636 / DEV-642: judged against the repository baselines the ledger
    # kept through every wiped attempt — a 61-line daemon in place of 6,130
    # lines is refused here, before any test can call it green.
    result.files, _synth_outcomes = core._write_role_files(
        db, spec, impl_task, spec_dir, result.files, role="synthesizer",
        retry=impl_task.retry_count)
    logger.info("spec %s: synthesis wrote %d files", spec.id, len(result.files))

    tests_passed, test_output = reviewer_stage._run_tests_with_guard(
        spec.id, spec_dir, framework, framework_opts,
        output_label="Original test runner output:",
        fail_log=("spec %s: synthesis test_output failed structural "
                  "validation (%s); forcing tests_passed=False to block "
                  "hallucinated PASS"),
    )
    try:
        write_text_nofollow(spec_dir / "test_output.txt", test_output)
    except OSError:
        pass
    # DEV-755: the repair below overwrites test_output.txt in place and, on a
    # rollback, restores the files underneath it. Capture synthesis as it
    # stands NOW or nothing of it survives the repair either way.
    snapshot_phase(spec_dir, "synthesis")
    logger.info("spec %s: synthesis test result: %s (%d chars)",
                spec.id, "PASS" if tests_passed else "FAIL", len(test_output))
    if tests_passed:
        return True, test_output

    # A near-miss gets ONE targeted repair round before the spec fails
    # (DEV-406). Bounded strictly: one extra agent call, only above the
    # pass-rate threshold, and a converted pass still flows through the
    # caller's release_approval gate exactly like a first-try synthesis
    # pass — never straight to DONE.
    #
    # DEV-469: a build failure produces no runner summary, so the pass rate is
    # unmeasurable and this used to skip the repair entirely — inverting the
    # intent, because a synthesis that fails to compile is usually *nearer* to
    # right than one that compiles and fails a third of its assertions. It is a
    # type or syntax slip, not a behavioural misunderstanding. That mattered
    # more once DEV-433 made synthesis reachable from build-driven exhaustion,
    # since every failure arriving that way is a build failure by construction.
    # Observed on spec_cc7dd609: synthesis died on two one-line type errors
    # with no repair attempted.
    report = _diagnostics.read(
        test_output, framework, passed=tests_passed,
        protected_paths=(framework_opts or {}).get("protected_paths"))
    rate = report.pass_rate
    build_failed = report.build_failure
    # DEV-547: the unmeasurable case is not always unexplained. Run 9 of
    # spec_9ff962b9 compiled, started all 19 tests and trapped — no summary, so
    # no pass rate, and no compiler error either — while the compiler had named
    # the defect as a warning on the exact line. Consulted only when nothing
    # failed to compile, since a real diagnostic is better feedback.
    warning_blocking: list = []
    if not build_failed and build_check.BLOCK_ON_BUILD_WARNINGS:
        warning_blocking = [w for w in report.warnings if w.blocking]
    if rate is None and build_failed:
        logger.info("spec %s: synthesis failed to build (%s) — one targeted "
                    "repair round", spec.id, build_failed)
    elif rate is None and warning_blocking:
        logger.info("spec %s: synthesis produced no test summary and no "
                    "compiler diagnostic, but %d blocking warning(s) on "
                    "generated code — one targeted repair round: %s",
                    spec.id, len(warning_blocking),
                    "; ".join(f"{w.located()} {w.message}"
                              for w in warning_blocking[:3]))
    elif rate is None:
        # No summary, no compiler diagnostic and nothing the compiler objected
        # to: the runner itself is suspect, which is the hallucinated-PASS case
        # the structural guard handles. Repairing generated code cannot fix
        # that, so do not spend the call.
        logger.info("spec %s: synthesis failure not measurable and shows no "
                    "compiler diagnostic — no repair round", spec.id)
        return tests_passed, test_output
    elif rate < _SYNTHESIS_REPAIR_MIN_RATE:
        logger.info("spec %s: synthesis %.0f%% pass, below the %.0f%% repair "
                    "threshold — no repair round", spec.id, rate * 100,
                    _SYNTHESIS_REPAIR_MIN_RATE * 100)
        return tests_passed, test_output
    else:
        logger.info("spec %s: synthesis near-miss (%.0f%% pass) — one targeted "
                    "repair round", spec.id, rate * 100)
    # DEV-522: tell the repair which kind of failure it is looking at. With
    # `rate is None` there are now two ways to be here — failed to build, or
    # DEV-547's compiled-but-contradicted — and `build_failed` separates them,
    # since the warning branch is only reachable when it is falsy. The two
    # early returns above have already discarded the unexplained and
    # far-from-passing cases. Both existing prompts stay byte-identical.
    # DEV-767: the located diagnostics, mapped onto the synthesized files.
    # Only a BUILD failure cites lines; a near-miss test failure does not, and
    # the filter below is a no-op without citations.
    cited = (_diagnostics.located_diagnostics(
                 test_output, [p for p, _ in result.files])
             if rate is None and build_failed else [])
    repair_messages = build_synthesis_repair_message(
        spec_md, design_md, result.files,
        reviewer_stage._extract_actionable_test_output(test_output, framework),
        build_diagnostic=build_failed if rate is None else None,
        warning_diagnostic=(build_feedback._format_build_warnings(warning_blocking)
                            if rate is None and not build_failed
                            and warning_blocking else None),
        reference_files=protected_files,
        cited_diagnostics=cited,
    )
    repair_meta: dict = {}
    try:
        repair_raw = _http.call_agent("implementer", repair_messages,
                                agent=_SYNTHESIS_AGENT,
                                max_tokens=synth_max_tokens, meta=repair_meta,
                                memory_query=spec_memory_query(spec_md),  # DEV-497
                                language=core._spec_language(spec))
    except Exception as exc:
        # DEV-651: `return False, test_output` used to fall through here, and
        # that is the signature of "the tests failed" — so a dead server on
        # the LAST model call of the run was charged to the implementer as a
        # verdict and ended the spec. The merge call above has asked the
        # DEV-629 question since it landed; the repair was never brought
        # along. A no-verdict requeues and the escape hatch tries again.
        logger.error("spec %s: synthesis repair call failed: %s", spec.id, exc)
        raise core.SynthesisNoVerdict(
            classify_exception(exc, role="synthesis_repair", phase="repair"))
    common._note_truncation(db, spec, impl_task, "synthesis_repair", repair_meta,
                     synth_max_tokens)
    repair = parse_implementer_response(repair_raw)
    if isinstance(repair, ParseError):
        logger.warning("spec %s: synthesis repair unparseable (%s) — keeping "
                       "the original failure", spec.id, repair.reason)
        return False, test_output

    # DEV-767: cite-or-refuse. Run 48's repair rewrote the renderer while all
    # 14 diagnostics sat in the test file; run 47's left the one cited line
    # alone and changed four others. Blocks for uncited files are dropped,
    # and a repair that changes no cited line is not worth the Mac round trip
    # — the verdict would be "not improved" by construction.
    cited_before: dict = {}
    for rel_path, _ in repair.files:
        try:
            target = artifact_path(spec_dir, rel_path)
        except ValueError:
            continue
        cited_before[rel_path] = (
            target.read_text() if target.is_file() else None)
    cite = citations.filter_repair_to_cited(repair.files, cited_before, cited)
    if cite.dropped:
        logger.warning("spec %s: synthesis repair emitted %d file(s) no "
                       "diagnostic cites — dropped: %s", spec.id,
                       len(cite.dropped), ", ".join(cite.dropped))
    if cite.refuse():
        logger.warning("spec %s: synthesis repair changed no cited line "
                       "(cited: %s; untouched: %s) — not built, keeping the "
                       "original failure", spec.id,
                       ", ".join(sorted({d.located() for d in cited}))[:400],
                       ", ".join(cite.untouched))
        db.record_event(EventKind.AGENT_RAN, spec_id=spec.id,
                        task_id=impl_task.id,
                        payload={"role": "synthesis_repair",
                                 **agent_event_fields(repair_meta),
                                 "trigger": "build_failure",
                                 "files_offered": len(result.files),
                                 "files_changed": 0,
                                 "refused": "no_cited_line_touched",
                                 "cited": [d.located() for d in cited][:40],
                                 "dropped_paths": cite.dropped,
                                 "untouched_paths": cite.untouched,
                                 "emitted_paths": [p for p, _ in repair.files]})
        # Keep the refused proposal inspectable (DEV-755's retention), then
        # leave the synthesis state exactly as it was.
        try:
            snap = spec_dir / "retry_history" / "synthesis_repair"
            snap.mkdir(parents=True, exist_ok=True)
            for rel_path, content in repair.files:
                if rel_path not in cited_before:
                    continue  # failed the traversal check above
                dest = snap / "refused" / rel_path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content)
            (snap / "repair_verdict.json").write_text(json.dumps({
                "repair_passed": False, "improved": False, "poisoned": [],
                "rolled_back": True, "refused": "no_cited_line_touched",
                "cited": [d.located() for d in cited][:40],
                "dropped_paths": cite.dropped,
                "untouched_paths": cite.untouched,
                "pre_repair_diagnostics": len(_attributed_diagnostics(test_output)),
                "post_repair_diagnostics": None}, indent=2))
        except OSError as exc:
            logger.warning("spec %s: could not snapshot the refused repair (%s)",
                           spec.id, exc)
        return False, test_output
    repair.files = cite.kept

    # DEV-541: the repair is a proposal, not a commit. Snapshot every path it
    # is about to touch, so a repair that comes back worse can be undone. This
    # is the last operation before the spec dies — whatever sits on disk when
    # this returns is what the run is judged on and what any later replay
    # reads — which makes it the least defensible place to keep unverified
    # output. Run 8 went 3 diagnostics → 14 here, and the 14 were what
    # survived. Note the parse-failure branch just above already declines to
    # overwrite on a bad repair; this extends the same care to a repair that
    # parses cleanly and is simply worse.
    pre_repair_state: dict[str, str | None] = {}
    for rel_path, _ in repair.files:
        try:
            target = artifact_path(spec_dir, rel_path)
        except ValueError:
            continue  # traversal — the write below will reject it too
        pre_repair_state[rel_path] = (
            target.read_text() if target.is_file() else None)
    pre_repair_diags = _attributed_diagnostics(test_output)

    # Overlay only the files the repair emitted; everything else stays.
    repair.files = build_check._normalize_generated_files(
        db, spec, impl_task, repair.files, "synthesis_repair",
        protected_files=protected_files)
    repair.files, _repair_outcomes = core._write_role_files(
        db, spec, impl_task, spec_dir, repair.files, role="synthesis_repair",
        retry=impl_task.retry_count)
    db.record_event(EventKind.AGENT_RAN, spec_id=spec.id,
                    task_id=impl_task.id,
                    payload={"role": "synthesis_repair",
                             **agent_event_fields(repair_meta),
                             # None when the repair was triggered by a build
                             # failure, which has no pass rate to report
                             # (DEV-469) — the reason is recorded instead.
                             "pre_repair_pass_rate": (
                                 round(rate, 3) if rate is not None else None),
                             # DEV-547 adds a third value; keeping the two
                             # existing spellings byte-identical so queries
                             # written against them still work.
                             "trigger": ("build_failure"
                                         if rate is None and build_failed
                                         else "build_warning" if rate is None
                                         else "near_miss"),
                             # DEV-522: this used to be a bare `files` count of
                             # what the repair EMITTED, which reads as what the
                             # repair was GIVEN — the repair is handed every
                             # synthesized file. That ambiguity sent a diagnosis
                             # of run 6 straight into a visibility bug that does
                             # not exist, so record both sides explicitly.
                             "files_offered": len(result.files),
                             "files_changed": len(repair.files),
                             "changed_paths": [p for p, _ in repair.files]})
    # `test_output` still holds the PRE-repair failure; the repair's own result
    # goes to a separate name so the rollback below has something to return.
    repair_passed, repair_output = reviewer_stage._run_tests_with_guard(
        spec.id, spec_dir, framework, framework_opts,
        output_label="Post-repair test runner output:",
        fail_log=("spec %s: post-repair test_output failed structural "
                  "validation (%s); forcing tests_passed=False"),
    )
    post_repair_diags = _attributed_diagnostics(repair_output)
    new_classes = sorted(set(post_repair_diags) - set(pre_repair_diags))

    # Keep the repair if it passed, or if it strictly reduced the number of
    # diagnostics. Anything else — more of them, or the same count rearranged —
    # is not evidence of progress, and the spec fails either way, so the state
    # with fewer known defects is the one worth keeping.
    #
    # Count occurrences, NOT distinct messages. A dropped import produces many
    # diagnostics repeating one message, so the deduplicated set barely moves
    # while the build collapses — run 8's repair output is 27 diagnostics from
    # 6 distinct messages. Comparing sets would have rolled that particular
    # case back too (6 > 3), but only by luck: a regression whose errors all
    # share a single message reads as an improvement, and there is a test
    # pinning exactly that shape.
    #
    # DEV-541 originally specified "more diagnostics OR any new class". That
    # over-rejects: a repair going 12 → 1 would be discarded merely because the
    # single survivor is new, which is plainly the wrong call. The count is the
    # criterion; new classes are reported, not vetoed.
    #
    # …with one exception, added after run 10 produced the mirror case. That
    # repair went 8 → 7, so count-only KEPT it — while what it had actually
    # done was invent a file redeclaring `Field`, a type owned by a protected
    # scaffold. Every one of those 7 diagnostics was the repair's own doing,
    # and none of them was reachable: the file it collided with is one the
    # pipeline may not edit, so no later attempt could have resolved it either.
    #
    # So a new diagnostic class that names a symbol declared in a protected
    # file vetoes the repair regardless of the count. That is narrow on
    # purpose — it does not touch the 12 → 1 case, whose new class is about
    # ordinary generated code — and it keys on the one property that makes a
    # regression permanent rather than merely bad.
    improved, poisoned = _repair_verdict(
        repair_passed, pre_repair_diags, post_repair_diags, new_classes,
        protected_files)

    # DEV-755: snapshot the repair AS IT STANDS, before the rollback below
    # restores the pre-repair files over it. A rolled-back repair is exactly
    # the one nobody can inspect afterwards, and exactly the one whose verdict
    # is most likely to be wrong — run 45's was rolled back by a comparison
    # that could not see its own diagnostics.
    snapshot_phase(spec_dir, "synthesis_repair")
    # test_output.txt still holds SYNTHESIS's run at this point — the repair's
    # is only written further down, after the rollback. Put the repair's own
    # output into its snapshot explicitly, or the directory would carry the
    # previous phase's build and read as if the repair produced it.
    try:
        snap = spec_dir / "retry_history" / "synthesis_repair"
        write_text_nofollow(snap / "test_output.txt", repair_output)
        # And the verdict itself. The files say what the repair did; only this
        # says what the gate decided about it, and on a rollback the decision
        # is the thing under suspicion.
        (snap / "repair_verdict.json").write_text(json.dumps({
            "repair_passed": repair_passed,
            "improved": improved,
            "poisoned": poisoned,
            "rolled_back": not improved,
            "pre_repair_diagnostics": len(pre_repair_diags),
            "post_repair_diagnostics": len(post_repair_diags),
            "new_diagnostic_classes": sorted(new_classes),
            # names only: these are (path, content) pairs, and the
            # contents would be the whole protected scaffold.
            "protected_files": sorted(f[0] for f in protected_files),
        }, indent=2))
    except (OSError, TypeError, ValueError):
        pass

    if not improved:
        for rel_path, previous in pre_repair_state.items():
            try:
                target = artifact_path(spec_dir, rel_path)
            except ValueError:
                continue
            if previous is None:
                target.unlink(missing_ok=True)  # the repair invented this file
            else:
                ArtifactLedger.open(db, spec, spec_dir).restore(
                    rel_path, previous, role="synthesis_repair",
                    task_id=impl_task.id, retry=impl_task.retry_count)
        repair_passed, repair_output = False, test_output

    db.record_event(EventKind.TEST_RAN, spec_id=spec.id, task_id=impl_task.id,
                    payload={"phase": "synthesis_repair",
                             "passed": repair_passed,
                             "errors_before": len(pre_repair_diags),
                             "errors_after": len(post_repair_diags),
                             "new_diagnostic_classes": new_classes,
                             # DEV-541: which protected symbols the repair
                             # collided with, empty when none. A rollback with
                             # a non-empty list is a different animal from one
                             # that merely failed to reduce the count.
                             "protected_symbols_hit": poisoned,
                             "rolled_back": not improved})

    try:
        write_text_nofollow(spec_dir / "test_output.txt", repair_output)
    except OSError:
        pass

    if repair_passed:
        outcome = "PASS"
    elif improved:
        outcome = (f"FAIL — repair improved the build "
                   f"({len(pre_repair_diags)} → {len(post_repair_diags)} "
                   f"diagnostics) but the suite still fails")
    elif poisoned:
        outcome = (f"FAIL — repair reduced the count "
                   f"({len(pre_repair_diags)} → {len(post_repair_diags)} "
                   f"diagnostics) but collided with protected symbol(s) "
                   f"{', '.join(poisoned)}; rolled back to the pre-repair "
                   f"state. A collision with a file the pipeline may not edit "
                   f"is unrecoverable, so a lower count does not make it "
                   f"progress")
    elif not pre_repair_diags and not post_repair_diags:
        # DEV-755: zero on BOTH sides of a failing build is not a verdict about
        # the repair — it means nothing parsed. Saying "did not improve" there
        # reports the instrument's blindness as a finding about the code, which
        # is what sent run 45's post-mortem down the wrong path. The rollback
        # still happens (an unmeasured repair is not evidence of progress), but
        # it says which of the two it is.
        outcome = ("FAIL — repair NOT MEASURABLE: the build failed but no "
                   "attributed diagnostics parsed on either side, so nothing "
                   "here compares the repair against the original. Rolled back "
                   "for lack of evidence, not for lack of improvement — treat "
                   "this as an instrument failure and check the build output "
                   "format before reading anything into it")
    else:
        outcome = (f"FAIL — repair did not improve the build "
                   f"({len(pre_repair_diags)} → {len(post_repair_diags)} "
                   f"diagnostics); rolled back to the pre-repair state")
    logger.info("spec %s: synthesis repair result: %s", spec.id, outcome)
    if new_classes:
        logger.info("spec %s: repair introduced %d diagnostic class(es) not "
                    "seen before it ran: %s", spec.id, len(new_classes),
                    "; ".join(new_classes[:3]))
    return repair_passed, repair_output


def _synthesis_cannot_emit(db: Database, spec: Spec,
                           spec_dir: Path) -> "Failure | None":
    """Terminal Failure when synthesis provably cannot produce its answer.

    Synthesis and its repair emit whole `<<<FILE:>>>` blocks — they never got
    the implementer's edit mode (DEV-581) — so an existing file costs its full
    size in OUTPUT tokens. When the files the merge must reproduce need more
    of the budget than it has, every possible response is a stub: run 28 asked
    for a 145,825-char executor.py inside 32,000 tokens, and DEV-636's shrink
    guard duly refused the 484-line and then the 156-line answer, 77 minutes
    after the dispatch. Manifest mode settles the same arithmetic up front
    with MANIFEST_WHOLE_FILE_MAX_CHARS (DEV-604); this is its counterpart for
    the escape hatch. Says the numbers so the operator sees the arithmetic
    rather than a stub refusal an hour later (DEV-649).
    """
    if settings.SYNTHESIS_EMIT_HEADROOM <= 0:
        return None
    spec_md_path = spec_dir / spec.source_md_path
    spec_md = spec_md_path.read_text() if spec_md_path.exists() else ""
    design_path = spec_dir / "design.md"
    design_md = design_path.read_text() if design_path.exists() else ""
    budget = implementer_max_tokens_for(design_md)
    allowed = int(budget * settings.SYNTHESIS_EMIT_HEADROOM)
    try:
        view = planning._spec_context(db, spec, spec_md, role="synthesizer").select(
            "synthesizer", planned=core._planned_implement_outputs(spec))
    except Exception as exc:   # a context problem must not mask the merge
        logger.warning("spec %s: could not size the synthesis emission (%s) — "
                       "dispatching anyway", spec.id, exc)
        return None
    planned = set(core._planned_implement_outputs(spec))
    must_emit = [(p, c) for p, c in view.existing_files if p in planned]
    if not must_emit:
        return None
    needed = whole_file_emission_tokens(must_emit)
    if needed <= allowed:
        return None
    biggest = max(must_emit, key=lambda pc: len(pc[1]))
    detail = (
        f"synthesis cannot emit its own answer: re-emitting "
        f"{len(must_emit)} existing planned output(s) whole needs ~{needed} "
        f"output tokens and the budget is {budget} "
        f"({allowed} after the {settings.SYNTHESIS_EMIT_HEADROOM:g} emission "
        f"headroom). Largest is `{biggest[0]}` at {len(biggest[1])} chars. "
        f"Synthesis has no edit mode, so every response it could give would "
        f"be a fragment the shrink guard refuses (DEV-649)")
    logger.error("spec %s: %s", spec.id, detail)
    common._anomaly(db, spec, None, "synthesizer", anomaly="synthesis_emission_over_budget",
             needed_tokens=needed, allowed_tokens=allowed, max_tokens=budget,
             paths=[p for p, _ in must_emit])
    return Failure(FailureClass.SYNTHESIS_FAILED, "synthesizer", "daemon",
                   detail, extra={"needed_tokens": needed,
                                  "allowed_tokens": allowed})


def _synthesize_or_fail(db: Database, spec: Spec, impl_task, reviewer_task,
                        feedback: str) -> "Failure | None":
    """The exhaustion escape hatch (DEV-433). Runs synthesis and either
    opens the release gate (None) or returns the terminal Failure. A
    synthesis call that produced no verdict is disposed of on the reviewer
    task and returns None — the spec stays alive."""
    logger.info("spec %s: max retries (%d) exhausted — attempting synthesis",
                spec.id, settings.MAX_RETRIES)
    # DEV-649: before the most expensive dispatch in the pipeline, check that
    # it could answer at all.
    cannot = _synthesis_cannot_emit(db, spec, db.spec_dir(spec.id))
    if cannot is not None:
        return cannot
    framework, framework_opts = "pytest", {}
    ts = core._load_plan(spec).get("test_strategy")
    if isinstance(ts, dict):
        framework = ts.get("framework", "pytest")
        framework_opts = {
            k: v for k, v in ts.items()
            if k not in ("framework", "required")
        }
    elif ts is not None:
        logger.warning("spec %s: synthesis: test_strategy is %s, not a mapping; "
                       "defaulting to pytest with no opts",
                       spec.id, type(ts).__name__)

    try:
        synth_passed, synth_output = _run_synthesis(
            db, spec, impl_task, db.spec_dir(spec.id), framework, framework_opts)
    except core.SynthesisNoVerdict as e:
        core._dispose(db, spec, reviewer_task, e.failure)
        return None
    if synth_passed:
        # DEV-636: 61 lines vs 6,130 must read as a red flag here, and a
        # write the ledger refused must be named — the suite may be green
        # only because the repository's own file filled the gap.
        ledger = ArtifactLedger.open(db, spec)
        synth_paths = ledger.landed_paths(roles=ATTEMPT_ROLES)
        # Synthesis wiped the workspace an earlier build check recorded, so
        # without a record of its own, delivery compares the merged files
        # against that older attempt's hashes and refuses the release.
        tested_payload = {"phase": "synthesis", "passed": True,
                          "retry": impl_task.retry_count}
        build_check._record_tested_manifest(db.spec_dir(spec.id),
                                [(p, "") for p in synth_paths], tested_payload)
        db.record_event(EventKind.TEST_RAN, spec_id=spec.id,
                        task_id=impl_task.id, payload=tested_payload)
        size_block = ledger.size_block(
            synth_paths, "Synthesized files vs the repository version")
        refused = ledger.recent(roles=("synthesizer", "synthesis_repair"),
                                actions=REFUSALS)
        refused_block = ""
        if refused:
            refused_block = (
                "\n\n⚠ **SYNTHESIS WRITES REFUSED** (DEV-642 artifact "
                "ledger) — these files were NOT written; the tests ran "
                "against whatever the repository already holds:\n\n"
                + "\n".join(f"- `{e.requested or e.path}`: {e.action} — "
                             f"{e.detail}" for e in refused) + "\n")
        prompt_md = (
            f"## Release approval: {spec.title}\n\n"
            f"Spec ID: `{spec.id}`\n\n"
            f"**Synthesized after {settings.MAX_RETRIES} failed retries.** This "
            f"output merges the passing behaviors of every rotation "
            f"attempt; tests **PASSED** on it, but it has no reviewer "
            f"verdict.{size_block}{refused_block}\n\n"
            f"{gate_output.render_for_gate(synth_output, log_path=planning._test_log_path(db, spec))}\n\n"
            f"Approve to mark this spec as DONE, or reject to fail "
            f"the spec (implementer retries are exhausted).\n"
        )
        # One commit (DEV-919): the implementer closed, the reviewer parked
        # and the gate it is parked on. Apart, a crash between the last two
        # left the reviewer parked on a gate that was never opened.
        with db.transaction():
            db.update_task_status(impl_task.id, TaskStatus.DONE)
            db.block_task_on_gate(
                spec_id=spec.id,
                task_id=reviewer_task.id,
                gate_type=GateType.RELEASE_APPROVAL,
                prompt_md=prompt_md,
            )
        logger.info("spec %s: synthesis PASSED — release_approval gate "
                    "created", spec.id)
        return None

    logger.error("spec %s: synthesis FAILED — marking spec failed", spec.id)
    tail = (synth_output or "").strip().splitlines()
    return Failure(FailureClass.SYNTHESIS_FAILED, "implementer", "tests",
                   f"synthesis failed after {settings.MAX_RETRIES} retries: "
                   f"{tail[-1] if tail else 'no output'}", feedback=feedback)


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
