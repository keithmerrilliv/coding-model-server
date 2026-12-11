"""DEV-912: a file the rejection note says to leave alone is not cited.

Three runs lost a retry, and one its life, to a note that named a file in
order to protect it: the prose tier cited every path the note named.
"""
import logging

import pytest

from coding_model_server.daemon import build_feedback

PY = "src/coding_model_autonomous/languages/python.py"
TEST = "tests/test_python_pack.py"
SEL = "tests/test_existing_tests_selection.py"
RUNNER = "src/coding_model_autonomous/test_runner.py"

SPEC_E9EE716B = (f"{TEST}: the new test imports an unused name; remove the import.\n"
                 f"Do not re-emit {PY}: its change is correct and is carried forward.")
RUN_54 = "Audioscape.swift needs no edit; do not re-emit it."
SPEC_9C90FAD4 = (f"In {RUNNER} the selection must use the base ref, fix that.\n"
                 f"The single assertion change in {SEL} was correct. Keep them as they were.")


def test_spec_e9ee716b_cites_only_the_test_file():
    assert build_feedback._cite_paths(SPEC_E9EE716B, {PY, TEST}) == {TEST: "prose"}


def test_run_54_cites_nothing():
    known = {"Sources/App/Audioscape.swift", "Sources/App/Mixer.swift"}
    assert build_feedback._cite_paths(RUN_54, known) == {}


def test_spec_9c90fad4_keeps_the_file_it_said_to_keep():
    assert build_feedback._cite_paths(SPEC_9C90FAD4, {RUNNER, SEL}) == {RUNNER: "prose"}


@pytest.mark.parametrize("note", [
    "please fix main.js",
    "main.js is fine except line 3, fix that",
    "main.js is correct but the export name should be `run`",
    "Leave main.js alone.\nOn reflection main.js needs the null check.",
    "Do not change main.js lightly: rename `go` to `run`.",
])
def test_when_in_doubt_the_file_is_cited(note):
    assert build_feedback._cite_paths(note, {"src/main.js", "src/other.js"}) == {
        "src/main.js": "prose"}


def test_a_diagnostic_position_still_wins_over_a_leave_alone_sentence():
    note = "main.js:12: error: x is not defined\nmain.js is correct, leave it."
    assert build_feedback._cite_paths(note, {"src/main.js"}) == {"src/main.js": "diagnostic"}


def test_the_log_says_why_it_was_not_cited(caplog):
    known = {PY, TEST}
    with caplog.at_level(logging.INFO):
        build_feedback._log_citations(
            "spec_x", SPEC_E9EE716B, build_feedback._cite_paths(SPEC_E9EE716B, known), known)
    assert "say to leave it alone" in caplog.text and PY in caplog.text
    assert "no diagnostic or fenced position" not in caplog.text
