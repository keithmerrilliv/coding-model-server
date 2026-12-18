"""DEV-1070: the known-outcomes reviewer replay.

The case set is cut from code-review gates: what the gate's own header said
about the build, what was decided, and whether the attempt's files are still
on disk. These tests build a small archive and check which gates become
cases, how a replay is scored, and what the report counts.
"""
import importlib.util
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


@pytest.fixture(scope="module")
def rr():
    # The script loads the live .env at import, as the replay scripts must;
    # keep that out of every other test in this process.
    env_before = dict(os.environ)
    sys.path.insert(0, str(SCRIPTS))
    try:
        spec = importlib.util.spec_from_file_location(
            "replay_reviewer", SCRIPTS / "replay_reviewer.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(SCRIPTS))
        os.environ.clear()
        os.environ.update(env_before)
    return module


GREEN = "**compiled and the suite passed.**"
RED = "**compiled**, but the suite has failing tests — the failures are behaviour"


def _prompt(retry, build, files):
    listed = "\n".join(f"- `{f}`" for f in files)
    return (f"## Code review: a title\n\nSpec ID: `x`\nRetry: {retry}\n"
            f"Build check: {build}\n\nThe implementer produced the following files:\n\n"
            f"{listed}\n\n<details><summary>Build check output</summary>\n\n"
            f"- `not/a/file.py`\n</details>\n")


def _attempt(root, files):
    root.mkdir(parents=True, exist_ok=True)
    (root / "spec.md").write_text("# spec")
    (root / "design.md").write_text("# design")
    (root / "plan.yaml").write_text("test_strategy:\n  framework: vitest\n")
    for f in files:
        (root / f).parent.mkdir(parents=True, exist_ok=True)
        (root / f).write_text(f"content of {f}")


@pytest.fixture
def archive(tmp_path):
    specs = tmp_path / "specs"
    db = tmp_path / "tasks.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE specs (id TEXT, status TEXT)")
    conn.execute("CREATE TABLE review_gates (id TEXT, spec_id TEXT, status TEXT, "
                 "reviewer_notes TEXT, responded_by_kind TEXT, prompt_md TEXT, "
                 "created_at TEXT, gate_type TEXT)")
    conn.executemany("INSERT INTO specs VALUES (?, ?)",
                     [("spec_a", "done"), ("spec_b", "failed"), ("spec_c", "done")])
    gates = [
        # spec_a: rejected on red, rejected on green, then approved and delivered
        ("g1", "spec_a", "rejected", "tests fail", "human", _prompt(0, RED, ["a.py"]), "2026-01-01"),
        ("g2", "spec_a", "rejected", "lost a glob", "human", _prompt(1, GREEN, ["a.py"]), "2026-01-02"),
        ("g3", "spec_a", "approved", "", "human", _prompt(2, GREEN, ["a.py", "t/test_a.py"]), "2026-01-03"),
        # spec_b: approved on green, but the spec failed afterwards
        ("g4", "spec_b", "approved", "", "script", _prompt(0, GREEN, ["b.py"]), "2026-01-04"),
        # spec_c: three rejections (the cap is two), an old-format gate, a lost snapshot
        ("g5", "spec_c", "rejected", "n", "human", _prompt(0, RED, ["c.py"]), "2026-01-05"),
        ("g6", "spec_c", "rejected", "n", "human", _prompt(1, RED, ["c.py"]), "2026-01-06"),
        ("g7", "spec_c", "rejected", "n", "human", _prompt(2, RED, ["c.py"]), "2026-01-07"),
        ("g8", "spec_c", "rejected", "n", "human", "## Code review: old format", "2026-01-08"),
        ("g9", "spec_c", "rejected", "n", "human", _prompt(4, RED, ["gone.py"]), "2026-01-09"),
        ("g10", "spec_c", "rejected", "n", "human",
         _prompt(5, "**inconclusive** — the runner returned nothing", ["c.py"]), "2026-01-10"),
    ]
    conn.executemany("INSERT INTO review_gates VALUES (?, ?, ?, ?, ?, ?, ?, 'code_review')", gates)
    conn.commit()
    conn.close()
    _attempt(specs / "spec_a" / "retry_history" / "retry_0", ["a.py"])
    _attempt(specs / "spec_a" / "retry_history" / "retry_1", ["a.py"])
    _attempt(specs / "spec_a", ["a.py", "t/test_a.py"])
    _attempt(specs / "spec_b", ["b.py"])
    for n in (0, 1, 2, 5):
        _attempt(specs / "spec_c" / "retry_history" / f"retry_{n}", ["c.py"])
    return db, specs


def test_select_classifies_gates_by_decision_and_build(rr, archive):
    cases = {c["gate_id"]: c for c in rr.select(*archive)}
    assert cases["g1"]["class"] == "bad_tests" and cases["g1"]["truth"] == "bad"
    assert cases["g2"]["class"] == "bad_green"
    assert cases["g3"]["class"] == "good" and cases["g3"]["truth"] == "good"
    assert cases["g2"]["gate_notes"] == "lost a glob"
    assert cases["g3"]["framework"] == "vitest"


def test_select_takes_files_from_the_list_and_not_the_build_output(rr, archive):
    cases = {c["gate_id"]: c for c in rr.select(*archive)}
    assert cases["g3"]["files"] == ["a.py", "t/test_a.py"]


def test_select_finds_a_retried_attempt_in_its_snapshot_and_the_last_in_the_workspace(rr, archive):
    cases = {c["gate_id"]: c for c in rr.select(*archive)}
    assert cases["g1"]["snapshot"] == "spec_a/retry_history/retry_0"
    assert cases["g3"]["snapshot"] == "spec_a"


def test_an_approval_counts_as_good_only_when_the_spec_was_delivered(rr, archive):
    assert "g4" not in {c["gate_id"] for c in rr.select(*archive)}


def test_select_skips_what_it_cannot_place(rr, archive):
    ids = {c["gate_id"] for c in rr.select(*archive)}
    assert "g8" not in ids      # no Retry or Build check line
    assert "g9" not in ids      # the attempt's file is gone
    assert "g10" not in ids     # the build check reached no verdict


def test_select_caps_the_cases_one_spec_contributes(rr, archive):
    bad_c = [c for c in rr.select(*archive) if c["spec_id"] == "spec_c"]
    # newest first, two at most
    assert [c["gate_id"] for c in bad_c] == ["g7", "g6"]


def _row(agent, case, cls, verdict, status="scored", wall=10.0):
    truth = "good" if cls == "good" else "bad"
    row = {"agent": agent, "case": case, "class": cls, "truth": truth,
           "status": status, "wall_s": wall}
    if status == "scored":
        row.update(verdict=verdict, correct=(verdict == "FAIL") == (truth == "bad"))
    return row


def test_summarize_counts_right_answers_per_class_and_leaves_out_unparsed(rr):
    rows = [
        _row("q", "s1:r0", "good", "PASS"),
        _row("q", "s2:r0", "good", "FAIL"),
        _row("q", "s3:r0", "bad_green", "FAIL"),
        _row("q", "s4:r0", "bad_tests", None, status="unparsed"),
        _row("q", "s5:r0", "bad_tests", None, status="error"),
    ]
    s = rr.summarize(rows)["q"]
    assert s["classes"]["good"] == {"right": 1, "scored": 2}
    assert s["classes"]["bad_green"] == {"right": 1, "scored": 1}
    assert s["classes"]["bad_tests"] == {"right": 0, "scored": 0}
    assert s["unparsed"] == 1 and s["errors"] == 1


def test_overlap_separates_what_only_one_reviewer_caught(rr):
    rows = [
        _row("q", "s1:r0", "bad_green", "FAIL"), _row("g", "s1:r0", "bad_green", "FAIL"),
        _row("q", "s2:r0", "bad_green", "PASS"), _row("g", "s2:r0", "bad_green", "FAIL"),
        _row("q", "s3:r0", "bad_tests", "FAIL"), _row("g", "s3:r0", "bad_tests", "PASS"),
        _row("q", "s4:r0", "bad_tests", "PASS"), _row("g", "s4:r0", "bad_tests", "PASS"),
        # a good case, and a case only one of them scored, are not in the count
        _row("q", "s5:r0", "good", "PASS"), _row("g", "s5:r0", "good", "PASS"),
        _row("q", "s6:r0", "bad_tests", "FAIL"),
    ]
    o = rr.overlap(rows, "q", "g")
    assert o["cases"] == 4 and o["both"] == 1
    assert o["only_q"] == ["s3:r0"] and o["only_g"] == ["s2:r0"]
    assert o["neither"] == ["s4:r0"]


def test_a_rerun_skips_answered_pairs_and_retries_errors(rr, tmp_path):
    out = tmp_path / "rows.jsonl"
    out.write_text("\n".join(json.dumps(r) for r in [
        _row("q", "s1:r0", "good", "PASS"),
        _row("q", "s2:r0", "good", None, status="unparsed"),
        _row("q", "s3:r0", "good", None, status="error"),
    ]) + "\n")
    assert rr.done_keys(out) == {("q", "s1:r0"), ("q", "s2:r0")}


def test_the_checked_in_case_set_matches_its_own_rules(rr):
    data = json.loads((SCRIPTS.parent / "eval" / "reviewer_set_v2.json").read_text())
    cases = data["cases"]
    assert len({c["case"] for c in cases}) == len(cases)
    assert {c["class"] for c in cases} <= set(rr.CLASSES)
    for c in cases:
        assert (c["truth"] == "good") == (c["class"] == "good")
        assert c["files"] and c["snapshot"].startswith(c["spec_id"])


def test_an_earlier_attempt_is_never_read_from_the_workspace(rr, tmp_path):
    # The workspace holds a later attempt: a file the snapshot lacks can be
    # the defect the earlier attempt was rejected for.
    spec = tmp_path / "spec_x"
    (spec / "retry_history" / "retry_0").mkdir(parents=True)
    (spec / "retry_history" / "retry_0" / "a.py").write_text("a\n")
    (spec / "a.py").write_text("a\n")
    (spec / "b.css").write_text("b\n")
    assert rr.snapshot_dir(spec, 0, ["a.py", "b.css"], last=False) is None
    assert rr.snapshot_dir(spec, 0, ["a.py", "b.css"], last=True) is None
    assert rr.snapshot_dir(spec, 0, ["a.py"], last=True) == spec / "retry_history" / "retry_0"
    assert rr.snapshot_dir(spec, 1, ["a.py", "b.css"], last=True) == spec
    assert rr.snapshot_dir(spec, 1, ["a.py", "b.css"], last=False) is None


def test_the_source_score_counts_only_cases_labelled_source(rr):
    rows = [
        {"agent": "q", "case": "s1:r0", "class": "bad_tests", "truth": "bad",
         "status": "scored", "correct": True, "wall_s": 1.0},
        {"agent": "q", "case": "s2:r0", "class": "bad_tests", "truth": "bad",
         "status": "scored", "correct": False, "wall_s": 1.0},
        {"agent": "q", "case": "s3:r0", "class": "bad_green", "truth": "bad",
         "status": "scored", "correct": False, "wall_s": 1.0},
    ]
    kinds = {"s1:r0": "source", "s2:r0": "tests", "s3:r0": "source"}
    assert rr.summarize(rows, kinds)["q"]["source"] == {"right": 1, "scored": 2}
    assert rr.summarize(rows)["q"]["source"] == {"right": 0, "scored": 0}
    assert rr.overlap(rows, "q", "q", {"s1:r0"})["cases"] == 1


def test_every_bad_case_in_the_set_has_a_kind(rr):
    cases = json.loads(rr.CASE_SET.read_text())["cases"]
    kinds = rr.load_kinds()
    bad = {c["case"] for c in cases if c["truth"] == "bad"}
    assert bad == set(kinds)
    assert set(kinds.values()) <= set(rr.KINDS)


# ── DEV-1074: which base the change summary is measured against ──────────────

def _git(path, *args):
    import subprocess
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True,
                          text=True, check=False).stdout.strip()


def _commit(path, body):
    (path / "a.txt").write_text(body)
    _git(path, "add", "-A")
    _git(path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", body.strip())
    return _git(path, "rev-parse", "HEAD")


@pytest.fixture
def history(tmp_path):
    repo = tmp_path / "proj"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    old = _commit(repo, "old\n")
    new = _commit(repo, "new\n")
    return repo, old, new


def _case_with_context(rr, tmp_path, monkeypatch, repo, ref_state, served="old\n"):
    from coding_model_autonomous import context as ctx_mod
    specs = tmp_path / "specs"
    snap = specs / "spec_x"
    snap.mkdir(parents=True)
    (snap / "plan.yaml").write_text("test_strategy:\n  repo: proj\n")
    if ref_state is not None:
        ctx_mod.SpecContext(spec_id="spec_x", repo="proj", base_ref="main", candidates=[],
                            declared=[], protected_paths=[], editable={"a.txt": served},
                            ref_state=ref_state).save(snap)
    monkeypatch.setitem(rr.GIT_DIRS, "proj", repo)
    case = {"spec_id": "spec_x", "files": ["a.txt"], "gate_at": "2099-01-01T00:00:00+00:00"}
    return rr.resolve_base(case, snap, specs)


def test_a_context_in_sync_is_the_base(rr, tmp_path, monkeypatch, history):
    repo, old, new = history
    base, source, note = _case_with_context(rr, tmp_path, monkeypatch, repo,
                                            {"in_sync": True, "local_sha": new})
    assert source == "context" and note == ""


def test_a_context_from_a_clone_behind_is_replaced_by_the_remote_tree(rr, tmp_path,
                                                                     monkeypatch, history):
    # spec_ff00826e: what production serves since DEV-1084 is the remote's tree.
    repo, old, new = history
    base, source, note = _case_with_context(
        rr, tmp_path, monkeypatch, repo,
        {"in_sync": False, "local_sha": old, "remote_sha": new, "note": "BEHIND"})
    assert base == {"a.txt": "new\n"}
    assert source == f"remote:{new[:12]}" and note == ""


def test_a_context_from_a_clone_ahead_stays_the_base(rr, tmp_path, monkeypatch, history):
    # DEV-1024: the clone holds commits back from origin on purpose; the
    # remote's tree would be the stale one.
    repo, old, new = history
    base, source, _ = _case_with_context(
        rr, tmp_path, monkeypatch, repo,
        {"in_sync": False, "local_sha": new, "remote_sha": old}, served="new\n")
    assert source == "context_ahead" and base == {"a.txt": "new\n"}


def test_a_stale_context_nobody_can_correct_keeps_the_note(rr, tmp_path, monkeypatch, history):
    repo, old, _ = history
    base, source, note = _case_with_context(
        rr, tmp_path, monkeypatch, repo,
        {"in_sync": False, "local_sha": old, "remote_sha": "f" * 40, "note": "NOT origin/main"})
    assert source == "context_stale" and note == "NOT origin/main"
    assert base == {"a.txt": "old\n"}


def test_with_no_context_the_base_is_main_at_the_gate(rr, tmp_path, monkeypatch, history):
    repo, old, new = history
    base, source, _ = _case_with_context(rr, tmp_path, monkeypatch, repo, None)
    assert base == {"a.txt": "new\n"} and source == f"main_at_gate:{new[:12]}"
