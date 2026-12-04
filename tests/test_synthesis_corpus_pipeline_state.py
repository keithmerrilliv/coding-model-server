"""DEV-987: the synthesis corpus never offers the pipeline's own state as code.

An attempt that wrote nothing has a ledger naming nothing, so the corpus falls
back to walking the snapshot. Every snapshot carries what the workspace keeps
across retries, among it the context stage's context.json, which holds the
repository context the run was shown (707,760 chars on spec_a0305340). The
walk offered it as the attempt's one file. Synthesis then put it back in
the prompt as the newest attempt, and the server refused the call with a 413.
"""
import json

from coding_model_autonomous.context import CONTEXT_FILE
from coding_model_autonomous.retry_policy import (
    _CORPUS_DENYLIST, _PRESERVE_ON_RETRY, _read_retry_attempts,
)
from coding_model_autonomous.workspace import LEDGER_FILE


def _pipeline_state(root):
    root.mkdir(parents=True, exist_ok=True)
    (root / CONTEXT_FILE).write_text(json.dumps({"protected": {"big.py": "x" * 5000}}))
    (root / "spec.md").write_text("# spec\n")
    (root / "design.md").write_text("# design\n")
    (root / "implementer_response.md").write_text("raw\n")


def test_an_attempt_that_wrote_nothing_contributes_no_files(tmp_path):
    """The spec_a0305340 shape: a ledger that names no landed code."""
    spec_dir = tmp_path / "spec"
    snap = spec_dir / "retry_history" / "retry_0"
    _pipeline_state(snap)
    (snap / LEDGER_FILE).write_text(json.dumps({"entries": []}))
    _pipeline_state(spec_dir)
    (spec_dir / LEDGER_FILE).write_text(json.dumps({"entries": []}))

    attempts = _read_retry_attempts(spec_dir)

    # The snapshot stays an attempt (its test summary still says how it
    # failed) with nothing to merge; the live tree, holding no code, is not
    # an attempt at all.
    assert [a["files"] for a in attempts] == [{}], (
        "pipeline state was offered to synthesis as attempt code")


def test_a_pre_ledger_walk_keeps_the_code_and_drops_the_context(tmp_path):
    """No ledger at all: the walk still finds what the attempt wrote."""
    spec_dir = tmp_path / "spec"
    snap = spec_dir / "retry_history" / "retry_0"
    _pipeline_state(snap)
    (snap / "src").mkdir()
    (snap / "src" / "app.py").write_text("print(1)\n")
    _pipeline_state(spec_dir)

    attempts = _read_retry_attempts(spec_dir)

    assert [set(a["files"]) for a in attempts] == [{"src/app.py"}]


def test_whatever_survives_a_retry_is_kept_out_of_the_corpus():
    """The structural half: a name added to _PRESERVE_ON_RETRY is excluded
    without anyone remembering to list it twice."""
    assert _PRESERVE_ON_RETRY <= _CORPUS_DENYLIST
    assert CONTEXT_FILE in _CORPUS_DENYLIST
