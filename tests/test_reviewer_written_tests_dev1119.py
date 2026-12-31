"""The reviewer is not asked to type out tests the attempt already has (DEV-1119).

Its prompt ended "write test files" whatever the attempt held, and in 27 of 38
December calls the answer was the implementer's own file, byte for byte."""
import pytest

from coding_model_autonomous.messages import build_reviewer_message
from coding_model_autonomous.workspace import (
    ACTION_RENAMED, ACTION_WRITTEN, REFUSED_COLLISION, ArtifactLedger, WriteOutcome)

CODE = ("src/pkg/a.py", "def a():\n    return 1\n")
PY = ("tests/test_a.py", "from pkg.a import a\n\ndef test_a():\n    assert a() == 1\n")
SWIFT = ("Tests/CoreTests/GameTests.swift", "import Testing\n@Test func moves() { #expect(true) }\n")
JS = ("web/core.test.js", "test('moves', () => { assert.equal(1, 1) })\n")
ASK = "Your task: write test files and review the implementation. "


def _task(files):
    return build_reviewer_message("spec", "design", files)[1]["content"].rsplit("---", 1)[1]


@pytest.mark.parametrize("tests", [PY, SWIFT, JS])
def test_written_tests_are_named_and_not_asked_for_again(tests):
    task = _task([CODE, tests])
    assert ASK not in task
    assert f"- `{tests[0]}`" in task and CODE[0] not in task
    assert "Do not write them out again" in task and "NEW test file" in task
    assert "<<<REVIEW>>>" in task                # the verdict is still asked for


@pytest.mark.parametrize("files", [
    [CODE],
    [CODE, ("tests/conftest.py", "import pytest\n\n@pytest.fixture\ndef db():\n    return 1\n")],
    [CODE, ("tests/data/case.json", "{}")],
])
def test_an_attempt_without_tests_is_asked_for_them_as_before(files):
    assert ASK in _task(files)


def test_a_test_file_the_budget_left_out_is_not_called_shown():
    msg = build_reviewer_message("spec", "design", [CODE], omitted_code=[PY[0]])[1]["content"]
    assert ASK in msg and "Files NOT shown" in msg


def _outcome(action, identical=False):
    return WriteOutcome("tests/test_a.py", None, action, "reviewer", "implementer",
                        detail="d", identical=identical)


def test_an_identical_copy_raises_no_warning_at_the_gate():
    same = _outcome(REFUSED_COLLISION, identical=True)
    assert ArtifactLedger.outcomes_block([same, _outcome(ACTION_WRITTEN)], "HEADING") == ""


@pytest.mark.parametrize("real", [_outcome(REFUSED_COLLISION), _outcome(ACTION_RENAMED)])
def test_a_real_refusal_or_rename_still_does(real):
    same = _outcome(REFUSED_COLLISION, identical=True)
    block = ArtifactLedger.outcomes_block([same, real], "HEADING")
    assert "HEADING" in block and block.count("\n- ") == 1
