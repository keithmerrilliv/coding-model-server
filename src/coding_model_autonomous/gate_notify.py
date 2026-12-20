"""Phone notifications for gates waiting on a human (DEV-1116).

A gate is otherwise visible only to someone who runs
``coding-model-autonomous gates`` or opens the dashboard. In December 2026
gates waited 108 hours in all, the long ones overnight while nobody was
watching. This worker announces each open gate once, through a command the
operator configures, and reminds a few times while it stays open.

A park (DEV-629: a no-verdict cap reached) always opens a clarification gate
whose prompt starts "## Infrastructure gate", so watching open gates covers
parks too; a park is announced at high priority.

The command is the host's own, never a URL or a topic held here: on zooshly
it is ``/usr/local/bin/zooshly-notify`` (DEV-519), which reads the ntfy topic
from a root-owned env file. It is called as ``CMD TITLE PRIORITY TAGS MESSAGE``.

Configuration (environment):

- ``CODING_MODEL_NOTIFY_CMD``: the command. Unset or empty, nothing is sent.
- ``CODING_MODEL_GATE_NOTIFY=0``: off switch, even with a command set.
- ``CODING_MODEL_NOTIFY_GRACE_S`` (default 60): a gate younger than this is not
  announced yet, so a gate a watching session answers at once costs no ping.
- ``CODING_MODEL_NOTIFY_REMIND_S`` (default 7200): time between reminders.
- ``CODING_MODEL_NOTIFY_MAX_REMINDERS`` (default 3): reminders per gate after
  the first announcement.
- ``CODING_MODEL_NOTIFY_POLL_S`` (default 30): how often open gates are read.

Never under pytest: ``build_gate_notifier`` returns None while
``PYTEST_CURRENT_TEST`` is set, so no test can reach the phone even if the
command is in the environment (the tests-must-not-reach-live-server rule).

Design rules, as for the Jira sync worker: it runs on its own thread, never
blocks the orchestrator's loop, and a failed send is logged and dropped.
State is in memory. At start the gates already open are counted as announced
(the daemon's startup log names them), so a restart costs no burst of pings;
their reminders continue from the restart.
"""
from __future__ import annotations

import logging
import os
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional, Sequence

logger = logging.getLogger(__name__)

# title, priority, tags, message
Sender = Callable[[str, str, str, str], None]

PARK_PREFIX = "## Infrastructure gate"
LINE_MAX = 200


@dataclass
class _Sent:
    count: int
    last: float


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number; using %s", name, raw, default)
        return default


def first_line(prompt_md: str) -> str:
    """The prompt's first non-empty line, without heading marks, at most
    LINE_MAX characters."""
    for line in (prompt_md or "").splitlines():
        text = line.strip().lstrip("#").strip()
        if text:
            return text if len(text) <= LINE_MAX else text[:LINE_MAX - 1] + "…"
    return ""


def is_park(gate: Any) -> bool:
    return (gate.prompt_md or "").lstrip().startswith(PARK_PREFIX)


def _gate_type(gate: Any) -> str:
    return str(getattr(gate.gate_type, "value", gate.gate_type))


def _created_ts(gate: Any) -> float:
    created: datetime = gate.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return created.timestamp()


def gate_message(gate: Any, spec_title: str, *,
                 reminder: int = 0) -> tuple[str, str, str, str]:
    """(title, priority, tags, message) for one gate. ``reminder`` is 0 for
    the first announcement, then 1, 2, … for each reminder."""
    park = is_park(gate)
    kind = _gate_type(gate)
    what = "spec parked" if park else f"{kind} gate open"
    title = f"coding-model: {what}"
    if reminder:
        title = f"Still waiting ({reminder}): {what}"
    priority = "high" if park else "default"
    tags = "warning" if park else "hourglass"
    lines = [
        spec_title or gate.spec_id,
        f"{kind} · {gate.id} · spec {gate.spec_id}",
    ]
    basis = first_line(gate.prompt_md)
    if basis:
        lines.append(basis)
    lines.append(f"coding-model-autonomous review {gate.id} --approve")
    return title, priority, tags, "\n".join(lines)


class GateNotifier:
    """Announce open gates through ``send``; see the module docstring."""

    def __init__(self, db: Any, send: Sender, *, grace_s: float = 60.0,
                 remind_s: float = 7200.0, max_reminders: int = 3,
                 poll_s: float = 30.0,
                 clock: Callable[[], float] = time.time) -> None:
        self._db = db
        self._send = send
        self.grace_s = grace_s
        self.remind_s = remind_s
        self.max_reminders = max_reminders
        self.poll_s = poll_s
        self._clock = clock
        self._sent: dict[str, _Sent] = {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def prime(self) -> int:
        """Count the gates open now as announced; return how many."""
        now = self._clock()
        gates = self._db.list_open_gates()
        for gate in gates:
            self._sent.setdefault(gate.id, _Sent(count=1, last=now))
        return len(gates)

    def _due(self, gate: Any, now: float) -> Optional[int]:
        """None when nothing is due, else the reminder number (0 = first)."""
        state = self._sent.get(gate.id)
        if state is None:
            return 0 if now - _created_ts(gate) >= self.grace_s else None
        if state.count > self.max_reminders:
            return None
        if now - state.last >= self.remind_s:
            return state.count
        return None

    def _spec_title(self, spec_id: str) -> str:
        try:
            spec = self._db.get_spec(spec_id)
        except Exception:
            logger.exception("gate-notify: could not read spec %s", spec_id)
            return ""
        return spec.title if spec is not None else ""

    def tick(self) -> int:
        """Send whatever is due; return how many messages were sent."""
        now = self._clock()
        try:
            gates = self._db.list_open_gates()
        except Exception:
            logger.exception("gate-notify: could not list open gates")
            return 0
        open_ids = {gate.id for gate in gates}
        for gone in set(self._sent) - open_ids:
            del self._sent[gone]
        sent = 0
        for gate in gates:
            reminder = self._due(gate, now)
            if reminder is None:
                continue
            message = gate_message(gate, self._spec_title(gate.spec_id),
                                   reminder=reminder)
            try:
                self._send(*message)
            except Exception:
                logger.exception("gate-notify: sending for gate %s failed",
                                 gate.id)
            # Counted even when the send failed: a broken channel must not
            # turn into a retry every poll.
            self._sent[gate.id] = _Sent(count=reminder + 1, last=now)
            sent += 1
        return sent

    def start(self) -> None:
        if self._thread is not None:
            return
        primed = self.prime()
        logger.info("gate-notify: on (grace %.0fs, reminder every %.0fs, at most "
                    "%d); %d gate(s) already open counted as announced",
                    self.grace_s, self.remind_s, self.max_reminders, primed)
        self._thread = threading.Thread(target=self._run, name="gate-notify",
                                        daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                logger.exception("gate-notify tick failed; continuing")
            self._stop.wait(self.poll_s)


def command_sender(cmd: Sequence[str], *, timeout: float = 30.0) -> Sender:
    """A Sender that runs ``cmd TITLE PRIORITY TAGS MESSAGE``."""
    argv = list(cmd)

    def send(title: str, priority: str, tags: str, message: str) -> None:
        result = subprocess.run([*argv, title, priority, tags, message],
                                capture_output=True, text=True,
                                timeout=timeout, check=False)
        if result.returncode != 0:
            logger.warning("gate-notify: %s exited %d: %s", argv[0],
                           result.returncode, (result.stderr or "").strip()[:300])

    return send


def build_gate_notifier(db: Any) -> Optional[GateNotifier]:
    """The notifier the environment asks for, or None when it is off."""
    if os.getenv("CODING_MODEL_GATE_NOTIFY", "1").strip() == "0":
        logger.info("gate-notify: off (CODING_MODEL_GATE_NOTIFY=0)")
        return None
    raw = os.getenv("CODING_MODEL_NOTIFY_CMD", "").strip()
    if not raw:
        logger.info("gate-notify: off (CODING_MODEL_NOTIFY_CMD is not set)")
        return None
    if os.getenv("PYTEST_CURRENT_TEST"):
        return None
    return GateNotifier(
        db, command_sender(shlex.split(raw)),
        grace_s=_env_float("CODING_MODEL_NOTIFY_GRACE_S", 60.0),
        remind_s=_env_float("CODING_MODEL_NOTIFY_REMIND_S", 7200.0),
        max_reminders=int(_env_float("CODING_MODEL_NOTIFY_MAX_REMINDERS", 3)),
        poll_s=_env_float("CODING_MODEL_NOTIFY_POLL_S", 30.0),
    )
