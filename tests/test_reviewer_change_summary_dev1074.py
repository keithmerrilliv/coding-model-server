"""DEV-1074: the reviewer is told what an attempt changed against the repository."""
from coding_model_autonomous import settings
from coding_model_autonomous.messages import (
    build_reviewer_message, reviewer_change_summary)

BASE = "".join(f"def f{i}():\n    return {i}\n\n" for i in range(40))
EDITED = BASE.replace("return 7\n", "return 70\n")


def test_an_edited_file_gets_its_counts_and_its_diff():
    out = reviewer_change_summary(
        [("src/pkg/a.py", EDITED)], {"src/pkg/a.py": BASE}, "pytest")
    assert "`src/pkg/a.py`: edited, 1 line(s) added and 1 removed" in out
    assert "### Diff of `src/pkg/a.py`" in out
    assert "-    return 7" in out and "+    return 70" in out
    assert "Computed by the pipeline" in out


def test_a_path_the_repository_lacks_is_a_new_file():
    out = reviewer_change_summary(
        [("src/pkg/a.py", EDITED), ("tests/test_a.py", "def test_x():\n    pass\n")],
        {"src/pkg/a.py": BASE}, "pytest")
    assert "`tests/test_a.py`: new file, 2 line(s)" in out
    assert "declare 1 test function(s) in 1 file(s)" in out


def test_a_fragment_of_a_large_file_is_flagged():
    out = reviewer_change_summary(
        [("src/pkg/a.py", "def f0():\n    return 0\n")], {"src/pkg/a.py": BASE}, "pytest")
    assert "most of the repository file is gone" in out


def test_a_diff_past_the_budget_leaves_the_counts(monkeypatch):
    monkeypatch.setattr(settings, "REVIEWER_DIFF_MAX_CHARS", 50)
    out = reviewer_change_summary(
        [("src/pkg/a.py", EDITED)], {"src/pkg/a.py": BASE}, "pytest")
    assert "diff too long to show" in out
    assert "### Diff" not in out


def test_an_unchanged_file_says_so_and_has_no_diff():
    out = reviewer_change_summary(
        [("src/pkg/a.py", BASE)], {"src/pkg/a.py": BASE}, "pytest")
    assert "identical to the repository's version" in out
    assert "### Diff" not in out


def test_with_no_base_only_the_test_count_is_reported():
    out = reviewer_change_summary(
        [("tests/test_a.py", "def test_x():\n    pass\n")], None, "pytest")
    assert "new file" not in out
    assert "declare 1 test function(s)" in out


def test_a_framework_that_cannot_count_and_no_base_says_nothing():
    assert reviewer_change_summary([("src/a.rs", "fn a() {}")], {}, "cargo_test") == ""
    assert reviewer_change_summary([], {"a.py": BASE}, "pytest") == ""


def test_the_summary_sits_after_the_files_and_its_absence_changes_nothing():
    files = [("src/pkg/a.py", EDITED)]
    plain = build_reviewer_message("spec", "design", files)
    assert plain == build_reviewer_message("spec", "design", files, change_summary="")
    summary = reviewer_change_summary(files, {"src/pkg/a.py": BASE}, "pytest")
    user = build_reviewer_message("spec", "design", files, change_summary=summary)[1]["content"]
    assert user.index("### src/pkg/a.py") < user.index("## What this attempt changes")


def test_a_base_from_a_stale_clone_is_said_first():
    # spec_ff00826e: the base lacked a glob the remote had, so the attempt's
    # diff against it looked like a correct one-line edit.
    out = reviewer_change_summary(
        [("src/pkg/a.py", EDITED)], {"src/pkg/a.py": BASE}, "pytest",
        stale_note="this clone's main is BEHIND the delivery repository")
    assert "may be out of date" in out
    assert "BEHIND the delivery repository" in out
    assert out.index("may be out of date") < out.index("`src/pkg/a.py`: edited")


def test_no_stale_note_without_one():
    out = reviewer_change_summary(
        [("src/pkg/a.py", EDITED)], {"src/pkg/a.py": BASE}, "pytest")
    assert "may be out of date" not in out
