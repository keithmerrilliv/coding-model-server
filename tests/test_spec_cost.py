"""scripts/spec_cost.py: what one spec cost (DEV-971, DEV-977 item 2).

A synthetic spec and monitor CSV with known answers: tokens and model time
from agent_ran (bookkeeping events excluded), wall-clock split at gates
someone outside the daemon answered, and energy integrated over the window
with gaps and blank sensors reported as not covered rather than zero.
"""
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

from coding_model_autonomous.models import GateType

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "spec_cost.py"
_spec = importlib.util.spec_from_file_location("spec_cost", SCRIPT)
sc = importlib.util.module_from_spec(_spec)
sys.modules["spec_cost"] = sc
_spec.loader.exec_module(sc)

T0 = "2026-12-01T00:00:00+00:00"


def _set(db, sql, *args):
    with db.transaction() as conn:
        conn.execute(sql, args)


@pytest.fixture
def world(db, tmp_path):
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    _set(db, "UPDATE specs SET created_at=?, updated_at=?, status='done' WHERE id=?",
         T0, "2026-12-01T00:10:00+00:00", spec.id)
    for payload in (
        {"role": "implementer", "agent": "a", "prompt_tokens": 1000,
         "completion_tokens": 100, "duration_ms": 60_000},
        {"role": "reviewer", "agent": "b", "prompt_tokens": 500,
         "completion_tokens": 50, "duration_ms": 30_000},
        {"role": "architect"},  # pre-DEV-528: a call with no telemetry
        {"role": "delivery", "model_call": False},  # bookkeeping, not a call
    ):
        _set(db, "INSERT INTO events (spec_id, kind, payload_json, created_at) "
                 "VALUES (?, 'agent_ran', ?, ?)", spec.id, json.dumps(payload),
             "2026-12-01T00:05:00+00:00")
    _set(db, "INSERT INTO events (spec_id, kind, payload_json, created_at) "
             "VALUES (?, 'planner_ran', ?, ?)", spec.id,
         json.dumps({"role": "planner", "agent": "p", "prompt_tokens": 200,
                     "completion_tokens": 20, "duration_ms": 10_000}),
         "2026-12-01T00:00:30+00:00")
    # A gate a person answered after 2 minutes, and one the daemon answered.
    human = db.create_gate(spec_id=spec.id, gate_type=GateType.PLAN_APPROVAL, prompt_md="p")
    db.respond_to_gate(human.id, "approved", responded_by=("human", "k"))
    _set(db, "UPDATE review_gates SET created_at=?, responded_at=? WHERE id=?",
         "2026-12-01T00:01:00+00:00", "2026-12-01T00:03:00+00:00", human.id)
    auto = db.create_gate(spec_id=spec.id, gate_type=GateType.CODE_REVIEW, prompt_md="p")
    db.respond_to_gate(auto.id, "rejected", responded_by=("pipeline", "automated_retry"))
    _set(db, "UPDATE review_gates SET created_at=?, responded_at=? WHERE id=?",
         "2026-12-01T00:06:00+00:00", "2026-12-01T00:09:00+00:00", auto.id)

    # Gate events were stamped now; keep the whole record inside the window.
    _set(db, "UPDATE events SET created_at=? WHERE spec_id=? AND created_at > ?",
         "2026-12-01T00:09:00+00:00", spec.id, "2026-12-01T00:10:00+00:00")

    # Monitor: 100 W GPU every 5 s for the first 8 minutes, then nothing
    # (a 2-minute gap); CPU blank throughout; one torn row.
    csv_path = tmp_path / "server_stats.csv"
    lines = ["timestamp,gpu_watts,cpu_watts,rag_db_bytes"]
    for i in range(0, 8 * 60, 5):
        m, s = divmod(i, 60)
        lines.append(f"2026-12-01T00:{m:02d}:{s:02d}+00:00,100.0,,1")
    lines.append("\0\0\0\0garbage,1,,1")
    csv_path.write_text("\n".join(lines) + "\n")

    conn = sqlite3.connect(f"file:{db.db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn, spec.id, sc.Samples.load(csv_path)


def test_tokens_and_model_time_skip_bookkeeping_and_report_coverage(world):
    conn, sid, samples = world
    r = sc.spec_cost(conn, sid, samples)
    assert r["calls"] == 4
    assert (r["prompt_tokens"], r["completion_tokens"]) == (1700, 170)
    assert r["token_coverage"] == pytest.approx(3 / 4)
    assert r["model_s"] == pytest.approx(100)
    assert r["by_role"]["planner"]["calls"] == 1


def test_wall_clock_counts_only_gates_answered_outside_the_daemon(world):
    conn, sid, samples = world
    r = sc.spec_cost(conn, sid, samples)
    assert r["wall_s"] == pytest.approx(600)
    assert r["gate_wait_s"] == pytest.approx(120)   # the human gate only
    assert r["other_s"] == pytest.approx(600 - 120 - 100)


def test_energy_counts_only_sampled_time_and_splits_gate_waits(world):
    conn, sid, samples = world
    r = sc.spec_cost(conn, sid, samples)
    gpu = r["energy"]["gpu"]
    assert gpu["coverage"] == pytest.approx(480 / 600)        # the 2-minute gap is not covered
    assert gpu["kwh_waiting"] == pytest.approx(100 * 120 / 3.6e6)
    assert gpu["kwh_active"] == pytest.approx(100 * 360 / 3.6e6)
    assert r["energy"]["cpu"]["coverage"] == 0                # blank sensor: n/m, not zero
    assert sc._kwh(r["energy"], "cpu") == "n/m"
    assert samples.unreadable_rows == 1


def test_specs_that_overlap_in_time_are_named(world):
    a = {"spec_id": "a", "start": T0, "end": "2026-12-01T00:10:00+00:00", "overlaps": []}
    b = {"spec_id": "b", "start": "2026-12-01T00:05:00+00:00",
         "end": "2026-12-01T00:20:00+00:00", "overlaps": []}
    c = {"spec_id": "c", "start": "2026-12-02T00:00:00+00:00",
         "end": "2026-12-02T00:01:00+00:00", "overlaps": []}
    sc._mark_overlaps([a, b, c])
    assert (a["overlaps"], b["overlaps"], c["overlaps"]) == (["b"], ["a"], [])


def test_no_monitor_samples_means_no_energy_figure(world):
    conn, sid, _ = world
    r = sc.spec_cost(conn, sid, None)
    assert r["energy"] == {}
