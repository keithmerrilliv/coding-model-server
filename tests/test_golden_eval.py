"""DEV-978: the golden-set instrument's pure parts: case selection's error
count, the start-from-state workspace, the batch plan and the report."""
import importlib
import inspect
import json
import os
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

# replay_implementer loads the live .env at import, as the scripts must; keep
# it out of every other test in this process (tests/seams/conftest.py does
# the same for the daemon).
_env_before = dict(os.environ)
import eval_report  # noqa: E402
import eval_repeat  # noqa: E402
import golden_select  # noqa: E402
import replay_implementer  # noqa: E402
for _k in set(os.environ) - set(_env_before):
    del os.environ[_k]


# ── selection ────────────────────────────────────────────────────────────────

def test_swift_errors_dedupe_by_file_line_and_message(tmp_path):
    (tmp_path / "build_failure.txt").write_text(
        "/Users/x/worktrees/s-1/App/Thing.swift:12:5: error: missing try\n"
        "/Users/x/worktrees/s-2/App/Thing.swift:12:5: error: missing try\n"
        "App/Thing.swift:40:1: error: static member used on instance\n"
        "App/Thing.swift:41:1: warning: unused value\n")
    errors = golden_select.build_errors(tmp_path, "xcodebuild_test")
    assert [(e[1], e[2]) for e in errors] == [(12, "missing try"),
                                              (40, "static member used on instance")]
    assert len({e[0] for e in errors}) == 1


def test_python_errors_are_the_E_lines(tmp_path):
    (tmp_path / "build_check_output.txt").write_text(
        "E   NameError: name 'pytest' is not defined\nE   assert 1 == 2\n")
    assert golden_select.build_errors(tmp_path, "pytest") == [
        ("", 0, "NameError: name 'pytest' is not defined")]


def test_the_frozen_golden_set_is_well_formed():
    golden = json.loads((REPO / "eval" / "golden_set_v1.json").read_text())
    assert golden["version"] == 1
    kinds = {c["kind"] for c in golden["cases"]}
    assert kinds == {"near_miss", "done_first"}
    for c in golden["cases"]:
        assert c["cutoff"] and c["retry"] >= 0
        if c["kind"] == "near_miss":
            assert 1 <= len(c["errors"]) <= 2
            assert len({e[0] for e in c["errors"]}) == 1


# ── start-from-state workspace ──────────────────────────────────────────────

def _archive(tmp_path):
    spec = tmp_path / "specs" / "spec_x"
    for i, design in enumerate(["design v0", "design v1"]):
        snap = spec / "retry_history" / f"retry_{i}"
        snap.mkdir(parents=True)
        (snap / "design.md").write_text(design)
        (snap / "spec.md").write_text("spec")
        (snap / "ledger.json").write_text(f"ledger after {i}")
        (snap / "App.swift").write_text(f"attempt {i} code")
    (spec / "design.md").write_text("design final")
    return tmp_path / "specs"


def test_a_retry_starts_from_the_previous_attempts_inputs(tmp_path):
    archive = _archive(tmp_path)
    ws = replay_implementer.build_workspace("spec_x", 2, tmp_path / "ws", archive=archive)
    assert (ws / "design.md").read_text() == "design v1"
    assert (ws / "ledger.json").read_text() == "ledger after 1"
    assert not (ws / "App.swift").exists()                       # cleaned, as the daemon does
    assert (ws / "retry_history" / "retry_0" / "App.swift").read_text() == "attempt 0 code"
    assert (ws / "retry_history" / "retry_1").is_dir()


def test_a_first_attempt_gets_its_design_but_not_its_own_ledger(tmp_path):
    archive = _archive(tmp_path)
    ws = replay_implementer.build_workspace("spec_x", 0, tmp_path / "ws", archive=archive)
    assert (ws / "design.md").read_text() == "design v0"
    assert not (ws / "ledger.json").exists()
    assert not (ws / "retry_history").exists()


def test_a_missing_snapshot_is_unreproducible(tmp_path):
    archive = _archive(tmp_path)
    with pytest.raises(replay_implementer.rs.Unreproducible):
        replay_implementer.build_workspace("spec_x", 3, tmp_path / "ws", archive=archive)


# ── the batch ────────────────────────────────────────────────────────────────

CASES = [{"spec_id": "spec_a", "retry": 1}, {"spec_id": "spec_b", "retry": 0}]


def test_the_plan_runs_agent_by_agent_and_skips_what_is_done():
    done = {("x", "spec_a:r1", 0)}
    todo = eval_repeat.plan(["x", "y"], CASES, 2, done)
    assert [(a, f"{c['spec_id']}:r{c['retry']}", r) for a, c, r in todo][:3] == [
        ("x", "spec_b:r0", 0), ("x", "spec_a:r1", 1), ("x", "spec_b:r0", 1)]
    assert [a for a, _, _ in todo] == ["x"] * 3 + ["y"] * 4


def test_done_keys_reads_the_output(tmp_path):
    out = tmp_path / "runs.jsonl"
    out.write_text(json.dumps({"agent": "x", "case": "spec_a:r1", "run": 0}) + "\nnot json\n")
    assert eval_repeat.done_keys(out) == {("x", "spec_a:r1", 0)}


def test_the_batch_waits_while_a_spec_is_in_flight(monkeypatch):
    states = [["spec_client"], ["spec_client"], []]
    monkeypatch.setattr(eval_repeat, "in_flight", lambda: states.pop(0))
    monkeypatch.setattr(eval_repeat.time, "sleep", lambda s: None)
    logged = []
    eval_repeat.wait_until_idle(1, log=logged.append)
    assert states == [] and len(logged) == 1 and "spec_client" in logged[0]


# ── the report ───────────────────────────────────────────────────────────────

def test_wilson_interval():
    lo, hi = eval_report.wilson(15, 20)
    assert 0.52 < lo < 0.54 and 0.88 < hi < 0.90
    assert eval_report.wilson(0, 0) == (0.0, 0.0)
    assert eval_report.wilson(0, 10)[0] == 0.0


def _row(agent, case, result, kind="near_miss", outcome="approved", status="scored", **kw):
    return {"agent": agent, "case": case, "kind": kind, "status": status, "result": result,
            "archived": {"outcome": outcome}, "model_s": 60, "wall_s": 70, "tokens": 1000,
            "failure": None if result == "pass" else "build_or_tests", **kw}


def test_summary_counts_only_scored_rows_and_reports_controls():
    rows = [_row("x", "a:r1", "pass"), _row("x", "b:r1", "fail"),
            _row("x", "c:r1", None, status="unreproducible"),
            _row("x", "d:r0", "pass", kind="done_first", outcome="approved"),
            _row("x", "e:r0", "pass", kind="done_first", outcome="rejected:compile"),
            _row("__empty__", "a:r1", "fail")]
    s = eval_report.summarise(rows)
    assert s["x"]["scored"] == 4 and s["x"]["passed"] == 3 and s["x"]["unreproducible"] == 1
    assert s["x"]["positive_control"] == {"done_cases": 2, "agree_with_archive": 1,
                                          "no_gate_excluded": 0}
    assert s["__empty__"]["passed"] == 0
    text = eval_report.markdown(s)
    assert "0/1 passed ✓" in text and "1/2 done-spec runs" in text


# ── the faithful repository read ─────────────────────────────────────────────

def test_a_path_the_archive_lacks_is_read_at_the_pinned_commit(tmp_path):
    import subprocess
    ref = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"],
                         capture_output=True, text=True).stdout.strip()
    ctx = tmp_path / "context.json"
    ctx.write_text(json.dumps({"editable": {"a.py": "archived"}, "protected": {},
                               "omitted": [{"path": "gone.py", "reason": "unreadable then"}]}))
    fetch = replay_implementer.faithful_fetch(
        ctx, framework="pytest", repo="coding-model-server", ref=ref,
        real_fetch=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no runner")))
    files, problems = fetch("coding-model-server", ["a.py", "pyproject.toml", "gone.py", "nope.py"])
    got = dict(files)
    assert got["a.py"] == "archived"                       # the archive wins
    assert "[project]" in got["pyproject.toml"]            # read at the pinned commit
    assert "gone.py: unreadable then" in problems          # the recorded reason stands
    assert any(p.startswith("nope.py: not in") for p in problems)


def test_without_a_pinned_commit_the_archive_answer_stands(tmp_path):
    ctx = tmp_path / "context.json"
    ctx.write_text(json.dumps({"editable": {}, "protected": {}, "omitted": []}))
    fetch = replay_implementer.faithful_fetch(ctx, framework="pytest", repo="other", ref=None,
                                              real_fetch=None)
    files, problems = fetch("other", ["x.py"])
    assert files == [] and problems == ["x.py: not found in the archive"]


def test_failure_class_comes_from_the_pipelines_own_event(tmp_path):
    import sqlite3
    db_path = tmp_path / "t.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE events (spec_id, kind, payload_json, created_at)")
    conn.execute("INSERT INTO events VALUES ('s', 'failure_classified', ?, '2026-12-06T10:00')",
                 (json.dumps({"cls": "parse_failure", "detail": "no FILE blocks"}),))
    conn.commit()
    conn.close()

    class Db:
        pass
    db = Db()
    db.db_path = db_path
    assert replay_implementer._failure_class(db, "s", None, since="2026-12-06T09:00") == "parse_failure"
    assert replay_implementer._classified(db, "s", "2026-12-06T09:00")["detail"] == "no FILE blocks"
    assert replay_implementer._classified(db, "s", "2026-12-06T11:00") == {}
    assert replay_implementer._failure_class(db, "s", {"passed": False}, since="2026-12-06T11:00") \
        == "build_or_tests"


# ── window tiers (DEV-1036) ──────────────────────────────────────────────────

TIERS = {"x": ["x_128k", "x_192k"]}


def _once(answers):
    """A stand-in for one replay: *answers* maps an agent to its row status."""
    seen = []

    def once(case, agent, scratch, **kw):
        seen.append(agent)
        status = answers[agent]
        row = {"case": "spec_a:r1", "agent": agent, "status": status}
        if status == "scored":
            row["result"] = "pass"
        return row
    return once, seen


def test_a_case_the_window_cannot_hold_moves_up_one_tier_at_a_time(tmp_path):
    once, seen = _once({"x": "ineligible", "x_128k": "ineligible", "x_192k": "scored"})
    row = replay_implementer.replay(CASES[0], "x", tmp_path, tiers=TIERS, once=once)
    assert seen == ["x", "x_128k", "x_192k"]
    assert row["agent"] == "x" and row["tier"] == "x_192k" and row["status"] == "scored"
    assert row["tiers_tried"] == ["x", "x_128k"]


def test_a_case_that_fits_never_touches_a_tier(tmp_path):
    once, seen = _once({"x": "scored"})
    row = replay_implementer.replay(CASES[0], "x", tmp_path, tiers=TIERS, once=once)
    assert seen == ["x"] and "tier" not in row and "tiers_tried" not in row


def test_a_failed_attempt_is_not_retried_on_a_larger_window(tmp_path):
    """Only a window that cannot hold the case moves it; a wrong answer or an
    unreachable runner is that agent's result."""
    once, seen = _once({"x": "unreproducible"})
    row = replay_implementer.replay(CASES[0], "x", tmp_path, tiers=TIERS, once=once)
    assert row["status"] == "unreproducible" and seen == ["x"]


def test_no_tier_large_enough_is_still_ineligible(tmp_path):
    once, seen = _once({"x": "ineligible", "x_128k": "ineligible", "x_192k": "ineligible"})
    row = replay_implementer.replay(CASES[0], "x", tmp_path, tiers=TIERS, once=once)
    assert row["status"] == "ineligible" and row["agent"] == "x"
    assert row["tiers_tried"] == ["x", "x_128k"] and row["tier"] == "x_192k"


def test_an_agent_without_tiers_is_replayed_once(tmp_path):
    once, seen = _once({"y": "ineligible"})
    row = replay_implementer.replay(CASES[0], "y", tmp_path, tiers=TIERS, once=once)
    assert seen == ["y"] and row["status"] == "ineligible" and "tiers_tried" not in row


def test_an_ineligible_row_from_before_the_tiers_is_run_again(tmp_path):
    out = tmp_path / "runs.jsonl"
    rows = [{"agent": "x", "case": "spec_a:r1", "run": 0, "status": "ineligible"},
            {"agent": "x", "case": "spec_b:r0", "run": 0, "status": "ineligible",
             "tiers_tried": ["x", "x_128k"]},
            {"agent": "y", "case": "spec_a:r1", "run": 0, "status": "ineligible"}]
    out.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert eval_repeat.done_keys(out, tiers=TIERS) == {("x", "spec_b:r0", 0), ("y", "spec_a:r1", 0)}


def test_the_report_reads_the_later_row_and_names_the_tier():
    rows = [_row("x", "big:r1", None, status="ineligible", run=0),
            _row("x", "big:r1", "pass", run=0, tier="x_128k"),
            _row("x", "a:r1", "fail", run=0),
            _row("y", "a:r1", "pass", run=0),
            _row("y", "big:r1", None, status="ineligible", run=0)]
    s = eval_report.summarise(rows)
    assert s["x"]["ineligible"] == 0 and s["x"]["scored"] == 2 and s["x"]["passed"] == 1
    assert s["x"]["by_tier"] == {"x_128k": {"n": 1, "passed": 1, "median_model_s": 60}}
    # the footing both agents share is the one case y could attempt
    assert s["x"]["common"] == {"cases": 1, "n": 1, "passed": 0, "rate": 0.0}
    assert s["y"]["common"]["rate"] == 1.0
    text = eval_report.markdown(s)
    assert "Window tier (`x` on `x_128k`): 1/1 passed" in text
    assert "Common cases: the 1 every agent" in text


def test_a_replay_records_what_the_daemon_did_to_complete_the_attempt(tmp_path):
    """A pass that needed a carried file or a follow-up call is still a pass,
    but a before/after comparison has to be able to count them."""
    import sqlite3
    db_path = tmp_path / "t.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE events (spec_id, kind, payload_json, created_at)")
    for payload in (
            {"anomaly": "outputs_carried_forward", "carried": ["a.py", "t.py"], "carried_cited": ["t.py"]},
            {"anomaly": "missing_output_follow_up", "asked": ["b.py"], "supplied": ["b.py"]},
            {"anomaly": "edit_fallback", "asked": ["c.py"], "supplied": [], "reasons": {"not_found": 2}}):
        conn.execute("INSERT INTO events VALUES ('s', 'agent_ran', ?, '2026-12-06T10:00')",
                     (json.dumps(payload),))
    conn.execute("INSERT INTO events VALUES ('s', 'agent_ran', ?, '2026-12-06T08:00')",
                 (json.dumps({"anomaly": "edit_fallback", "asked": ["old.py"], "supplied": ["old.py"]}),))
    conn.commit()
    conn.close()

    class Db:
        pass
    db = Db()
    db.db_path = db_path
    assert replay_implementer._assists(db, "s", "2026-12-06T09:00") == {
        "carried_cited": ["t.py"],
        "follow_up": {"asked": ["b.py"], "supplied": ["b.py"]},
        "edit_fallback": {"asked": ["c.py"], "supplied": [], "reasons": {"not_found": 2}}}
    assert replay_implementer._assists(db, "other", "2026-12-06T09:00") == {}


def test_the_report_counts_a_missing_output_one_way_in_old_rows_and_new():
    """Rows written before the class existed called it parse_failure; a report
    over both must not show the same event under two names."""
    def row(case, run, **kw):
        return {"agent": "a", "case": case, "kind": "near_miss", "run": run,
                "status": "scored", "result": "fail", **kw}
    rows = [
        row("s1:r2", 0, failure="parse_failure",
            failure_detail="1 planned implement output(s) not produced: t.py"),
        row("s2:r0", 0, failure="parse_failure",
            failure_detail="1 planned implement output(s) not produced: t.py"),
        row("s3:r1", 0, failure="missing_output", failure_sub={"t.py": "never_emitted"}),
        row("s4:r0", 0, failure="parse_failure", failure_detail="No <<<FILE: path>>> blocks"),
        {"agent": "a", "case": "s5:r1", "kind": "near_miss", "run": 0, "status": "scored",
         "result": "pass", "assists": {"carried_cited": ["t.py"]}},
        row("s6:r1", 0, failure="build_failure",
            assists={"edit_fallback": {"asked": ["m.py"], "supplied": ["m.py"]}}),
    ]
    s = eval_report.summarise(rows)["a"]
    assert s["failures"] == {"missing_output": 3, "parse_failure": 1, "build_failure": 1}
    assert s["missing_output"] == {"never_emitted": 2, "unrecorded": 1}
    assert s["assists"] == {"carried_cited": {"n": 1, "passed": 1},
                            "edit_fallback": {"n": 1, "passed": 0}}
    text = eval_report.markdown(eval_report.summarise(rows))
    assert "Missing output (`a`), per file: never_emitted 2, unrecorded 1" in text
    assert "carried_cited 1 (1 passed)" in text


# ── why a replay failed (DEV-1044) ───────────────────────────────────────────

PYTEST_RED = """\
    def test_one_call():
>       assert store.count() == 2
E       assert 1 == 2
E        +  where 1 = count()
tests/test_cancel_spec.py:41: AssertionError
=========================== short test summary info ============================
FAILED tests/test_cancel_spec.py::TestCancelSpec::test_one_call - assert 1 == 2
FAILED tests/test_cancel_spec.py::TestCancelSpec::test_the_reason - KeyError: 'reason'
========================= 2 failed, 40 passed in 1.2s ==========================
"""

PYTEST_COLLECTION = """\
E   ImportError: cannot import name 'TERMINAL' from 'pkg.models' (/x/pkg/models.py)
ERROR tests/test_cancel_spec.py
!!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!
"""


def test_a_red_pytest_run_names_its_tests_and_what_they_asserted():
    ev = replay_implementer.failure_evidence(PYTEST_RED)
    assert ev["n_failed"] == 2
    assert ev["failed"] == ["tests/test_cancel_spec.py::TestCancelSpec::test_one_call",
                            "tests/test_cancel_spec.py::TestCancelSpec::test_the_reason"]
    assert ev["errors"][0] == "assert 1 == 2"


def test_a_collection_error_is_evidence_though_no_test_ran():
    ev = replay_implementer.failure_evidence(PYTEST_COLLECTION)
    assert "failed" not in ev
    assert ev["errors"][0].startswith("ImportError: cannot import name 'TERMINAL'")
    assert replay_implementer._evidence_headline(ev).startswith("ImportError")


def test_a_compiler_error_is_located_and_listed_once():
    out = ("/Users/admin/work/AppTests/ThingTests.swift:11:19: error: call to main "
           "actor-isolated initializer 'init()' in a synchronous nonisolated context\n") * 2
    ev = replay_implementer.failure_evidence(out)
    assert ev["n_errors"] == 1
    assert ev["errors"][0].startswith("AppTests/ThingTests.swift:11: call to main actor-isolated")


def test_evidence_is_capped_and_never_guessed():
    assert replay_implementer.failure_evidence("") == {}
    assert replay_implementer.failure_evidence("nothing recognisable here\n") == {}
    many = "".join(f"E   AssertionError: case {i} {'x' * 400}\n" for i in range(30))
    ev = replay_implementer.failure_evidence(many)
    assert ev["n_errors"] == 30 and len(ev["errors"]) == replay_implementer.EVIDENCE_ERRORS
    assert all(len(e) <= replay_implementer.EVIDENCE_CHARS for e in ev["errors"])
    headline = replay_implementer._evidence_headline({"n_failed": 3, "failed": ["a", "b"]})
    assert headline == "3 test(s) failed: a, b"


def _scratch(tmp_path, agent="x"):
    spec = tmp_path / "scratch" / "spec_a-r1" / agent / "ws" / "spec_a"
    (spec / "tests").mkdir(parents=True)
    (spec / ".repo_overlay" / "src").mkdir(parents=True)
    (spec / "retry_history" / "retry_0").mkdir(parents=True)
    (spec / "implementer_response.md").write_text("<<<FILE: tests/test_a.py>>>")
    (spec / "tests" / "test_a.py").write_text("def test_a(): assert False\n")
    (spec / ".repo_overlay" / "src" / "big.py").write_text("x" * 1000)
    (spec / "retry_history" / "retry_0" / "old.md").write_text("old")
    return tmp_path / "scratch" / "spec_a-r1", spec


def test_a_failed_replay_keeps_its_own_files_and_not_the_archives(tmp_path):
    case_scratch, _ = _scratch(tmp_path)
    kept = eval_repeat.keep_failed(case_scratch, "spec_a", tmp_path / "kept")
    assert kept == tmp_path / "kept"
    names = sorted(str(p.relative_to(kept)) for p in kept.rglob("*") if p.is_file())
    assert names == ["x/implementer_response.md", "x/tests/test_a.py"]


def test_a_long_log_keeps_both_ends(tmp_path):
    case_scratch, spec = _scratch(tmp_path)
    (spec / "build_check_output.txt").write_text(
        "HEAD" + "." * (eval_repeat.KEEP_FILE_BYTES * 2) + "TAIL")
    kept = eval_repeat.keep_failed(case_scratch, "spec_a", tmp_path / "kept")
    text = (kept / "x" / "build_check_output.txt").read_text()
    assert text.startswith("HEAD") and text.endswith("TAIL") and "bytes cut (DEV-1044)" in text
    assert len(text) < eval_repeat.KEEP_FILE_BYTES + 200


def test_nothing_to_keep_is_none_and_never_an_error(tmp_path):
    assert eval_repeat.keep_failed(tmp_path / "absent", "spec_a", tmp_path / "kept") is None
    assert not (tmp_path / "kept").exists()


def test_the_batch_keeps_failures_beside_the_output_and_drops_passes(tmp_path, monkeypatch):
    golden = tmp_path / "golden.json"
    golden.write_text(json.dumps({"version": 1, "cases": [
        {"spec_id": "spec_a", "retry": 1, "kind": "near_miss"}]}))
    results = iter(["fail", "pass"])

    def replay(case, agent, scratch):
        spec = scratch / "spec_a-r1" / agent / "ws" / "spec_a"
        spec.mkdir(parents=True)
        (spec / "implementer_response.md").write_text("response")
        return {"case": "spec_a:r1", "agent": agent, "status": "scored",
                "result": next(results), "calls": []}
    monkeypatch.setattr(eval_repeat.ri, "replay", replay)
    monkeypatch.setattr(eval_repeat, "in_flight", lambda: [])
    out = tmp_path / "runs.jsonl"
    assert eval_repeat.main(["-a", "x", "--runs", "2", "--golden", str(golden),
                             "--out", str(out), "--scratch", str(tmp_path / "scratch")]) == 0
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert rows[0]["kept"] == str(tmp_path / "runs.failed" / "x" / "spec_a-r1-run0")
    assert (tmp_path / "runs.failed" / "x" / "spec_a-r1-run0" / "x" / "implementer_response.md").exists()
    assert "kept" not in rows[1]
    assert not (tmp_path / "scratch" / "spec_a-r1").exists()


def test_discard_failed_keeps_nothing(tmp_path, monkeypatch):
    golden = tmp_path / "golden.json"
    golden.write_text(json.dumps({"version": 1, "cases": [
        {"spec_id": "spec_a", "retry": 1, "kind": "near_miss"}]}))

    def replay(case, agent, scratch):
        (scratch / "spec_a-r1" / agent / "ws" / "spec_a").mkdir(parents=True)
        return {"case": "spec_a:r1", "agent": agent, "status": "scored", "result": "fail"}
    monkeypatch.setattr(eval_repeat.ri, "replay", replay)
    monkeypatch.setattr(eval_repeat, "in_flight", lambda: [])
    out = tmp_path / "runs.jsonl"
    eval_repeat.main(["-a", "x", "--runs", "1", "--golden", str(golden), "--out", str(out),
                      "--scratch", str(tmp_path / "scratch"), "--discard-failed"])
    assert "kept" not in json.loads(out.read_text())
    assert not (tmp_path / "runs.failed").exists()


def test_positive_control_leaves_out_attempts_that_reached_no_gate():
    """An archived attempt with no gate verdict has nothing to agree with:
    a replay passing it is neither agreement nor disagreement."""
    rows = [_row("x", "d:r0", "pass", kind="done_first", outcome="approved"),
            _row("x", "e:r0", "pass", kind="done_first", outcome="no_gate"),
            _row("x", "f:r0", "fail", kind="done_first", outcome="no_gate"),
            _row("x", "g:r0", "fail", kind="done_first", outcome="rejected:compile")]
    s = eval_report.summarise(rows)
    assert s["x"]["positive_control"] == {"done_cases": 2, "agree_with_archive": 2,
                                          "no_gate_excluded": 2}
    assert "2/2 done-spec runs (2 more left out" in eval_report.markdown(s)


def test_a_control_case_runs_as_often_as_it_says():
    import eval_repeat
    cases = [{"spec_id": "s1", "retry": 0}, {"spec_id": "s2", "retry": 1, "runs": 1}]
    todo = [(c["spec_id"], run) for _, c, run in eval_repeat.plan(["a"], cases, 3, set())]
    assert todo == [("s1", 0), ("s2", 0), ("s1", 1), ("s1", 2)]


def test_a_replay_whose_check_never_ran_is_run_again(tmp_path):
    import eval_repeat
    import replay_implementer
    out = tmp_path / "o.jsonl"
    row = {"agent": "a", "case": "s1:r0", "status": "unreproducible"}
    out.write_text("".join(json.dumps({**row, "run": i, "reason": why}) + "\n" for i, why in enumerate(
        (replay_implementer.NO_VERDICT, "runner unreachable", "the archive lacks retry_0",
         replay_implementer.TESTS_HUNG))))
    assert eval_repeat.done_keys(out) == {("a", "s1:r0", 2), ("a", "s1:r0", 3)}


def test_a_hung_test_run_is_told_from_a_check_that_never_ran():
    from replay_implementer import NO_VERDICT, TESTS_HUNG, no_verdict_reason
    assert no_verdict_reason("[vm] phases: boot 26.8s\nTests timed out after 1200s\n") == TESTS_HUNG
    assert no_verdict_reason("[vm] worktree sync failed: broken pipe") == NO_VERDICT
    assert no_verdict_reason("") == NO_VERDICT


def test_a_set_is_frozen_from_a_list_of_kept_cases():
    cand = golden_select.Candidate(
        kind="done_first", spec_id="s1", retry=0, framework="pytest", repo="r",
        archived_agent="a", archived_outcome="approved", cutoff="2026-12-01", snapshot=None)
    [row] = golden_select.chosen([cand], [{"case": "s1:r0", "note": "control", "runs": 1}])
    assert row["spec_id"] == "s1" and row["note"] == "control" and row["runs"] == 1
    assert "excluded" not in row and "case" not in row
    with pytest.raises(SystemExit, match="s2:r0"):
        golden_select.chosen([cand], [{"case": "s2:r0"}])
    with pytest.raises(SystemExit, match="twice"):
        golden_select.chosen([cand], [{"case": "s1:r0"}] * 2)


def test_a_finished_specs_retries_are_candidates_once_each(tmp_path, monkeypatch):
    import sqlite3
    monkeypatch.setattr(golden_select, "REPO", tmp_path)
    monkeypatch.setattr(golden_select, "ARCHIVE_SPECS", tmp_path / "specs")
    for r in (0, 1):
        (tmp_path / "specs" / "s1" / "retry_history" / f"retry_{r}").mkdir(parents=True)
    (tmp_path / "specs" / "s1" / "plan.yaml").write_text(
        "test_strategy: {framework: pytest, repo: r}\n")
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE specs (id, status, created_at)")
    conn.execute("CREATE TABLE events (spec_id, kind, created_at, task_id, payload_json)")
    conn.execute("CREATE TABLE review_gates (created_at, status, reviewer_notes, task_id, gate_type)")
    conn.executemany("INSERT INTO specs VALUES (?,?,'1')", [("s1", "done"), ("s2", "failed")])
    # Retry 2 was requeued without a verdict and planned twice; s2 never ended well.
    for i, (spec, retry) in enumerate([("s1", 0), ("s1", 1), ("s1", 2), ("s1", 2), ("s1", 3), ("s2", 1)]):
        conn.execute("INSERT INTO events VALUES (?,'attempt_planned',?,'t',?)", (
            spec, f"2026-12-0{i + 1}", json.dumps({"role": "implementer", "retry": retry, "agent": "a"})))
    found = golden_select.retries(conn, {("s1", 1)})
    assert [(c.spec_id, c.retry, c.cutoff, c.spec_status, c.excluded) for c in found] == [
        ("s1", 2, "2026-12-03", "done", None), ("s1", 3, "2026-12-05", "done", "no snapshot retry_2"),
        ("s2", 1, "2026-12-06", "failed", "no snapshot retry_0")]


def test_v2_is_frozen_as_the_decision_rule_records_it():
    import hashlib
    raw = (REPO / "eval" / "golden_set_v2.json").read_bytes()
    assert hashlib.sha256(raw).hexdigest() in (REPO / "eval" / "DECISION_RULE.md").read_text()
    golden = json.loads(raw)
    assert golden["version"] == 2 and len(golden["cases"]) == 40
    keys = {(c["spec_id"], c["retry"]) for c in golden["cases"]}
    assert len(keys) == 40 and all(c["note"] for c in golden["cases"])
    unpassable = {("spec_87747f8c", 1), ("spec_87747f8c", 2), ("spec_87747f8c", 3), ("spec_d1dbb976", 1)}
    assert not keys & unpassable


@pytest.mark.parametrize("script", ["replay_implementer", "replay_synthesis"])
def test_a_replay_only_patches_names_that_exist(script):
    """A mock of a name that is gone stops the whole golden set at its first
    case, and nothing else runs these scripts between two releases (DEV-1259)."""
    source = (Path(__file__).resolve().parents[1] / "scripts" / f"{script}.py").read_text()
    patched = re.findall(r'mock\.patch\.object\(\s*(\w+),\s*"(\w+)"', source)
    assert len(patched) >= 4
    homes = {name: importlib.import_module(f"{package}.{name}")
             for package, names in (("coding_model_autonomous", ("_http", "retry_policy", "settings", "test_runner")),
                                    ("coding_model_server.daemon", ("build_check", "implementer_stage",
                                                                    "reviewer_stage", "synthesis_stage")))
             for name in names}
    assert [f"{home}.{name}" for home, name in patched if not hasattr(homes[home], name)] == []


def test_a_replays_repository_read_takes_what_the_real_one_takes(tmp_path):
    """The pipeline swallows a read that fails, so a stand-in that refuses an
    argument shows the model no file at all and the replay goes on (DEV-1259)."""
    from coding_model_autonomous import test_runner
    context = tmp_path / "context.json"
    context.write_text(json.dumps({"editable": {"a.py": "text"}}))
    extra = list(inspect.signature(test_runner.fetch_repo_files).parameters)[2:]
    for fetch in (replay_implementer.rs.archived_fetch(context),
                  replay_implementer.faithful_fetch(context, framework="pytest", repo="r", ref=None, real_fetch=None)):
        assert fetch("r", ["a.py"], **dict.fromkeys(extra)) == ([("a.py", "text")], [])
