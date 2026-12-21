"""Three telemetry gaps found in December's telemetry (DEV-1120).

1. A clean design check wrote no event, so "how many designs passed" could
   not be counted: a first pass counted 22 designs reaching the gate with
   findings when the true number was 6.
2. Heartbeat rows were 57% of the event store: kept 14 days and swept only
   when the daemon started.
3. Release gates read "No framework verdict found" directly under a passing
   pytest run, because pytest's summary line was not read as a verdict.

The fixtures are this file's own (DEV-1130: a spec sandbox may not carry
tests/conftest.py).
"""
from __future__ import annotations

import json
import textwrap
from datetime import timedelta
from unittest import mock

import pytest

from coding_model_autonomous import _http, design_testability, test_runner
from coding_model_autonomous import db as _db
from coding_model_autonomous.diagnostics import summarize_test_output
from coding_model_autonomous.gate_output import render_for_gate
from coding_model_autonomous.models import EventKind, SpecStatus
from coding_model_server import orchestrator_daemon
from coding_model_server.daemon import architect_stage


@pytest.fixture
def db(tmp_path):
    from coding_model_autonomous.db import Database
    database = Database(db_path=tmp_path / "dev1120.sqlite",
                        workspace_root=tmp_path / "ws")
    yield database
    database.close_all()


# ── 1. every design check run is recorded ────────────────────────────────

PLAN = textwrap.dedent("""\
    title: "demo"
    language: swift
    test_strategy:
      framework: xcodebuild_test
      required: true
    phases:
      - name: design
        role: architect
        outputs: [design.md]
""")
DESIGN = "<<<DESIGN>>>\n# Architecture: Demo\n\n## Overview\nA cursor.\n<<<END>>>"


def _check_events(db, spec_id):
    return [json.loads(e.payload_json or "{}") for e in
            db.list_events_by_kind(spec_id=spec_id, kind=EventKind.AGENT_RAN,
                                   limit=200)
            if json.loads(e.payload_json or "{}").get("role") == "testability_check"]


def _run_architect(db, *, completeness=(), testability=(), mutability=(),
                   raises=None):
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    db.update_spec_status(spec.id, SpecStatus.EXECUTING, normalized_yaml=PLAN)
    spec_dir = db.spec_dir(spec.id)
    spec_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "spec.md").write_text("# Demo\n\nA cursor.\n")
    (spec_dir / "plan.yaml").write_text(PLAN)
    task = db.create_task(spec_id=spec.id, agent="dense_architect",
                          role="architect", title="design")

    def agent(role, messages, meta=None, max_tokens=None, **kw):
        if role == "architect":
            return DESIGN
        return "<<<DESIGN_REVIEW>>>\nVERDICT: PASS\n<<<END_DESIGN_REVIEW>>>"

    def check(result):
        def run(*_a, **_k):
            if raises is not None:
                raise raises
            return list(result)
        return run

    with mock.patch.object(_http, "call_agent", agent), \
            mock.patch.object(test_runner, "fetch_repo_files",
                              return_value=([], [])), \
            mock.patch.object(architect_stage.settings,
                              "TESTABILITY_CHECK_ENABLED", True), \
            mock.patch.object(design_testability, "check_design_completeness",
                              check(completeness)), \
            mock.patch.object(design_testability, "check_design_testability",
                              check(testability)), \
            mock.patch.object(design_testability, "check_declared_mutability",
                              check(mutability)):
        architect_stage._run_architect(db, db.get_spec(spec.id),
                                       db.get_task(task.id), spec_dir)
    return spec


def _finding():
    return design_testability.Finding(
        kind="missing_equatable", criterion="C1",
        detail="the assert compares values of type `Cursor`")


def test_a_clean_check_records_zero_findings(db):
    spec = _run_architect(db)
    (ev,) = _check_events(db, spec.id)
    assert ev["findings"] == 0
    assert ev["kinds"] == [] and ev["details"] == []
    assert ev["revised"] is False
    assert ev["rounds_used"] == 0
    assert ev["model_call"] is False


def test_a_check_with_findings_records_them_as_before(db):
    spec = _run_architect(db, testability=[_finding()])
    (ev,) = _check_events(db, spec.id)
    assert ev["findings"] == 1
    assert ev["kinds"] == ["missing_equatable"]
    assert ev["revised"] is True


def test_completeness_findings_are_not_a_clean_pass(db):
    spec = _run_architect(db, completeness=[_finding()])
    (ev,) = _check_events(db, spec.id)
    assert ev["findings"] == 1


def test_a_clean_pass_does_not_count_as_a_revision(db):
    spec = _run_architect(db)
    assert architect_stage._testability_rounds_used(db, spec.id) == 0


def test_a_check_that_raised_records_nothing(db):
    """A crash is not a clean pass: no event says the design was clean."""
    spec = _run_architect(db, raises=ValueError("regex blew up"))
    assert _check_events(db, spec.id) == []


def test_a_disabled_check_records_nothing(db):
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    with mock.patch.object(architect_stage.settings,
                           "TESTABILITY_CHECK_ENABLED", False):
        db.update_spec_status(spec.id, SpecStatus.EXECUTING, normalized_yaml=PLAN)
        spec_dir = db.spec_dir(spec.id)
        spec_dir.mkdir(parents=True, exist_ok=True)
        (spec_dir / "spec.md").write_text("# Demo\n")
        (spec_dir / "plan.yaml").write_text(PLAN)
        task = db.create_task(spec_id=spec.id, agent="dense_architect",
                              role="architect", title="design")
        with mock.patch.object(_http, "call_agent",
                               lambda role, *a, **k: DESIGN if role == "architect"
                               else "<<<DESIGN_REVIEW>>>\nVERDICT: PASS\n"
                                    "<<<END_DESIGN_REVIEW>>>"), \
                mock.patch.object(test_runner, "fetch_repo_files",
                                  return_value=([], [])):
            architect_stage._run_architect(db, db.get_spec(spec.id),
                                           db.get_task(task.id), spec_dir)
    assert _check_events(db, spec.id) == []


# ── 2. heartbeats are kept a day and swept hourly ────────────────────────

def _tick_at(db, age: timedelta):
    db.record_event(EventKind.DAEMON_TICK, payload={"poll_interval": 5.0})
    when = _db.utc_now() - age
    with db.transaction() as conn:
        conn.execute("UPDATE events SET created_at = ? WHERE id = "
                     "(SELECT MAX(id) FROM events)", (_db._iso(when),))


def _kinds(db):
    with db.transaction() as conn:
        return [r[0] for r in conn.execute("SELECT kind FROM events")]


def test_retention_is_one_day_and_the_sweep_is_hourly():
    assert orchestrator_daemon.HEARTBEAT_RETENTION_DAYS == 1
    assert orchestrator_daemon.HEARTBEAT_PRUNE_INTERVAL_S == 3600.0


def test_ticks_older_than_a_day_go_and_younger_ones_stay(db):
    _tick_at(db, timedelta(days=2))
    _tick_at(db, timedelta(hours=25))
    _tick_at(db, timedelta(hours=23))
    _tick_at(db, timedelta(minutes=1))
    assert orchestrator_daemon.prune_heartbeats(db) == 2
    assert _kinds(db).count(EventKind.DAEMON_TICK.value) == 2


def test_other_events_are_never_pruned(db):
    spec = db.create_spec(title="demo", source_md_path="spec.md")
    db.record_event(EventKind.AGENT_RAN, spec_id=spec.id,
                    payload={"role": "testability_check"})
    with db.transaction() as conn:
        conn.execute("UPDATE events SET created_at = ?",
                     (_db._iso(_db.utc_now() - timedelta(days=30)),))
    _tick_at(db, timedelta(days=30))
    assert orchestrator_daemon.prune_heartbeats(db) == 1
    assert EventKind.AGENT_RAN.value in _kinds(db)


# ── 3. pytest's summary line is its verdict ──────────────────────────────

@pytest.mark.parametrize("log, verdict, passed, failed", [
    ("tests/test_a.py ....\n==== 19 passed in 0.37s ====", "TEST RUN PASSED", 19, 0),
    ("....\n19 passed in 0.37s", "TEST RUN PASSED", 19, 0),
    ("==== 60 passed, 2 skipped, 3 warnings in 4.10s ====", "TEST RUN PASSED", 60, 0),
    ("FAILED tests/test_a.py::test_x - assert 1 == 2\n"
     "==== 1 failed, 37 passed in 2.00s ====", "TEST RUN FAILED", 37, 1),
    ("==== 3 failed in 0.20s ====", "TEST RUN FAILED", 0, 3),
    ("==== 385 passed, 12 errors in 3.19s ====", "TEST RUN FAILED", 385, 0),
    ("==== 4299 passed, 3 skipped, 16 warnings in 155.09s (0:02:35) ====",
     "TEST RUN PASSED", 4299, 0),
])
def test_the_pytest_summary_line_is_the_verdict(log, verdict, passed, failed):
    s = summarize_test_output(log)
    assert s.verdict == verdict
    assert (s.n_passed, s.n_failed) == (passed, failed)


def test_the_last_summary_line_wins():
    log = ("==== 1 failed, 2 passed in 1.00s ====\n"
           "rerun after the fix\n"
           "==== 3 passed in 1.00s ====")
    assert summarize_test_output(log).verdict == "TEST RUN PASSED"


def test_a_count_quoted_mid_log_is_not_a_verdict():
    s = summarize_test_output("the previous run had 5 passed in the log\n")
    assert s.verdict is None


def test_the_release_gate_no_longer_says_no_verdict_for_pytest():
    out = render_for_gate("tests/test_a.py ...\n==== 19 passed in 0.37s ====")
    assert "No framework verdict found" not in out
    assert "**TEST RUN PASSED** — 19 test(s) executed, 0 failed" in out


def test_xcodebuild_keeps_its_banner():
    log = ("Test case 'T.testA()' passed on 'My Mac' (0.001 seconds)\n"
           "** TEST SUCCEEDED **")
    assert summarize_test_output(log).verdict == "TEST SUCCEEDED"
