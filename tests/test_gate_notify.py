"""DEV-1116: gates waiting on a human are announced through a command.

No test sends anything: every notifier here is given a recording sender, and
build_gate_notifier refuses under pytest even with a command configured.
"""
from __future__ import annotations

import sys

import pytest

from coding_model_autonomous import Database, GateType
from coding_model_autonomous import gate_notify
from coding_model_autonomous.gate_notify import (
    GateNotifier,
    build_gate_notifier,
    command_sender,
    first_line,
    gate_message,
)

PARK_PROMPT = (
    "## Infrastructure gate: server_unreachable ×3 on the architect (DEV-629)\n\n"
    "Spec ID: `spec_x`\n"
)


class Recorder:
    def __init__(self, fail: bool = False):
        self.calls: list[tuple[str, str, str, str]] = []
        self.fail = fail

    def __call__(self, title, priority, tags, message):
        self.calls.append((title, priority, tags, message))
        if self.fail:
            raise RuntimeError("channel down")


class Clock:
    def __init__(self, now: float):
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def db(tmp_path):
    return Database(db_path=tmp_path / "tasks.sqlite",
                    workspace_root=tmp_path / "specs")


def _gate(db, prompt="## Plan ready for review\n\nbody", title="demo spec",
          gate_type=GateType.PLAN_APPROVAL):
    spec = db.create_spec(title=title, source_md_path="spec.md")
    return db.create_gate(spec_id=spec.id, gate_type=gate_type, prompt_md=prompt)


def _notifier(db, send, clock, **kw):
    kw.setdefault("grace_s", 60.0)
    kw.setdefault("remind_s", 7200.0)
    kw.setdefault("max_reminders", 2)
    return GateNotifier(db, send, clock=clock, **kw)


def test_a_gate_is_announced_once_after_the_grace_period(db):
    gate = _gate(db)
    t0 = gate.created_at.timestamp()
    send, clock = Recorder(), Clock(t0 + 10)
    n = _notifier(db, send, clock)

    assert n.tick() == 0          # younger than the grace period
    clock.now = t0 + 61
    assert n.tick() == 1
    clock.now = t0 + 120
    assert n.tick() == 0          # announced; no reminder yet

    title, priority, tags, message = send.calls[0]
    assert title == "coding-model: plan_approval gate open"
    assert priority == "default"
    assert tags == "hourglass"
    assert message.splitlines() == [
        "demo spec",
        f"plan_approval · {gate.id} · spec {gate.spec_id}",
        "Plan ready for review",
        f"coding-model-autonomous review {gate.id} --approve",
    ]


def test_reminders_follow_the_interval_and_stop_at_the_cap(db):
    gate = _gate(db)
    t0 = gate.created_at.timestamp()
    send, clock = Recorder(), Clock(t0 + 60)
    n = _notifier(db, send, clock, remind_s=100.0, max_reminders=2)

    assert n.tick() == 1          # first announcement
    clock.now += 99
    assert n.tick() == 0
    clock.now += 1
    assert n.tick() == 1          # reminder 1
    clock.now += 100
    assert n.tick() == 1          # reminder 2
    clock.now += 1000
    assert n.tick() == 0          # cap reached
    assert [c[0] for c in send.calls] == [
        "coding-model: plan_approval gate open",
        "Still waiting (1): plan_approval gate open",
        "Still waiting (2): plan_approval gate open",
    ]


def test_a_park_is_announced_at_high_priority(db):
    gate = _gate(db, prompt=PARK_PROMPT, gate_type=GateType.CLARIFICATION)
    send = Recorder()
    n = _notifier(db, send, Clock(gate.created_at.timestamp() + 60))

    assert n.tick() == 1
    title, priority, tags, message = send.calls[0]
    assert title == "coding-model: spec parked"
    assert priority == "high"
    assert tags == "warning"
    assert ("Infrastructure gate: server_unreachable ×3 on the architect "
            "(DEV-629)") in message


def test_an_answered_gate_is_forgotten(db):
    gate = _gate(db)
    t0 = gate.created_at.timestamp()
    send, clock = Recorder(), Clock(t0 + 60)
    n = _notifier(db, send, clock, remind_s=100.0)

    assert n.tick() == 1
    db.respond_to_gate(gate.id, "approved", "ok", responded_by=("human", "test"))
    clock.now += 1000
    assert n.tick() == 0
    assert n._sent == {}


def test_gates_open_at_start_are_not_announced_again(db):
    gate = _gate(db)
    t0 = gate.created_at.timestamp()
    send, clock = Recorder(), Clock(t0 + 5000)
    n = _notifier(db, send, clock, remind_s=100.0)

    assert n.prime() == 1
    assert n.tick() == 0          # counted as announced at start
    clock.now += 100
    assert n.tick() == 1          # its reminders continue
    assert send.calls[0][0] == "Still waiting (1): plan_approval gate open"


def test_a_failed_send_is_counted_and_not_retried_every_poll(db):
    gate = _gate(db)
    send = Recorder(fail=True)
    clock = Clock(gate.created_at.timestamp() + 60)
    n = _notifier(db, send, clock)

    assert n.tick() == 1
    clock.now += 30
    assert n.tick() == 0
    assert len(send.calls) == 1


def test_first_line_strips_heading_marks_and_is_bounded():
    assert first_line("\n\n### Design ready\nmore") == "Design ready"
    assert first_line("") == ""
    long = first_line("x" * 500)
    assert len(long) == gate_notify.LINE_MAX
    assert long.endswith("…")


def test_the_message_falls_back_to_the_spec_id_without_a_title(db):
    gate = _gate(db)
    title, _, _, message = gate_message(gate, "")
    assert message.splitlines()[0] == gate.spec_id
    assert title == "coding-model: plan_approval gate open"


def test_command_sender_passes_title_priority_tags_and_message(tmp_path):
    out = tmp_path / "args.txt"
    script = tmp_path / "fake_notify.py"
    script.write_text(
        "import sys, pathlib\n"
        f"pathlib.Path({str(out)!r}).write_text('\\x00'.join(sys.argv[1:]))\n")
    send = command_sender([sys.executable, str(script)])
    send("T", "high", "warning", "line 1\nline 2")
    assert out.read_text().split("\x00") == ["T", "high", "warning", "line 1\nline 2"]


def test_command_sender_logs_a_failing_command(caplog):
    send = command_sender([sys.executable, "-c", "import sys; sys.exit(3)"])
    send("T", "default", "", "m")
    assert "exited 3" in caplog.text


def test_build_is_off_without_a_command(db, monkeypatch):
    monkeypatch.delenv("CODING_MODEL_NOTIFY_CMD", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert build_gate_notifier(db) is None


def test_build_is_off_with_the_switch(db, monkeypatch):
    monkeypatch.setenv("CODING_MODEL_NOTIFY_CMD", "/bin/true")
    monkeypatch.setenv("CODING_MODEL_GATE_NOTIFY", "0")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert build_gate_notifier(db) is None


def test_build_refuses_under_pytest_even_with_a_command(db, monkeypatch):
    monkeypatch.setenv("CODING_MODEL_NOTIFY_CMD", "/bin/true")
    monkeypatch.delenv("CODING_MODEL_GATE_NOTIFY", raising=False)
    assert build_gate_notifier(db) is None


def test_build_reads_the_settings(db, monkeypatch):
    monkeypatch.setenv("CODING_MODEL_NOTIFY_CMD", "/bin/true --flag")
    monkeypatch.delenv("CODING_MODEL_GATE_NOTIFY", raising=False)
    monkeypatch.setenv("CODING_MODEL_NOTIFY_GRACE_S", "5")
    monkeypatch.setenv("CODING_MODEL_NOTIFY_REMIND_S", "600")
    monkeypatch.setenv("CODING_MODEL_NOTIFY_MAX_REMINDERS", "4")
    monkeypatch.setenv("CODING_MODEL_NOTIFY_POLL_S", "not a number")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    n = build_gate_notifier(db)
    assert n is not None
    assert (n.grace_s, n.remind_s, n.max_reminders, n.poll_s) == (5.0, 600.0, 4, 30.0)
