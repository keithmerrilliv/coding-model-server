#!/usr/bin/env python3
"""coding-model-orchestrator daemon.

Long-running process that drives autonomous-mode specs through their state
machine. This file is the entry point and the main loop: it schedules specs
and hands each to the stage its status calls for. The stages themselves
(plan → architect → implementer → reviewer, with retries routed by
outcome.dispose) live in the coding_model_server.daemon package; its
docstring lists the modules and the rules that keep them layered (DEV-1007).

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
    SpecStatus,
)
from coding_model_autonomous.jira_client import (
    AtlassianApiJiraClient,
    FakeJiraClient,
    JiraClient,
)
from coding_model_autonomous.jira_sync import JiraSync
from coding_model_autonomous import _http
from coding_model_autonomous.gate_notify import build_gate_notifier
from coding_model_autonomous import (
    test_runner,
)

from coding_model_server.daemon import common
from coding_model_server.daemon import planning
from coding_model_server.daemon import delivery_stage
from coding_model_server.daemon import execution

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

# DEV-1120: heartbeat rows carry one fact, that the daemon was alive at a
# time, and nothing reads one older than a day. Kept for a day (about 1,440
# rows) instead of 14 (about 20,000, 57% of the event store in December),
# and swept hourly rather than only at startup, so a long-running daemon
# does not grow them back.
HEARTBEAT_RETENTION_DAYS = 1
HEARTBEAT_PRUNE_INTERVAL_S = 3600.0


def prune_heartbeats(db) -> int:
    """Delete heartbeat (DAEMON_TICK) rows older than the retention; returns
    how many went. Other events are never touched."""
    pruned = db.prune_daemon_ticks(older_than_days=HEARTBEAT_RETENTION_DAYS)
    if pruned:
        logger.info("pruned %d DAEMON_TICK heartbeat events (>%d day(s) old)",
                    pruned, HEARTBEAT_RETENTION_DAYS)
    return pruned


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
        def for_its_spec():
            with _http.for_spec(spec_id):
                return fn(*args)

        fut = self._pool.submit(for_its_spec)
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
        (SpecStatus.EXECUTING, "execution", execution._process_executing, None),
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
    # nothing else deletes from events. Repeated hourly by the heartbeat
    # thread (DEV-1120).
    prune_heartbeats(db)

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

    # DEV-1116: announce gates waiting on a human through the host's notify
    # command (off unless CODING_MODEL_NOTIFY_CMD is set). Its own thread,
    # like the Jira sync: a slow or broken channel never blocks the loop.
    gate_notifier = build_gate_notifier(db)
    if gate_notifier is not None:
        gate_notifier.start()

    flag = common._shutdown_flag
    flag.install_handlers()

    HEARTBEAT_INTERVAL = 60.0
    last_prune = time.monotonic()

    def _heartbeat_loop():
        nonlocal last_prune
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
            if time.monotonic() - last_prune >= HEARTBEAT_PRUNE_INTERVAL_S:
                last_prune = time.monotonic()
                try:
                    prune_heartbeats(db)
                except Exception:
                    logger.exception("heartbeat prune failed")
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
        if gate_notifier is not None:
            gate_notifier.stop()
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
