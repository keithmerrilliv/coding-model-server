"""DEV-946: a FILE or END_FILE marker delimits a block only when it owns its line.

spec_74269dcd's tests hold FILE markers inside f-strings. Matched anywhere in
the text, the first in-string END_FILE cut the test file at 1,564 of 2,197
characters, the in-string FILE opened a junk `tests/test_a.py`, and on the next
attempt a marker in the model's prose opened a block that swallowed
thinking.py, which was then charged as a planned file the model never emitted.
"""
import pytest

import coding_model_server.orchestrator_daemon as d
from coding_model_server.daemon import implementer_stage
from coding_model_server.daemon import code_generation
from coding_model_server.daemon import planning
from coding_model_server.daemon import core
from coding_model_autonomous.executor import (
    ImplementerResult, ParseError, parse_implementer_response,
    parse_reviewer_response,
)
from coding_model_autonomous.parsers import _file_blocks

OPEN = "<<<FILE: {}>>>"
CLOSE = "<<<END_FILE>>>"


def _block(path: str, body: str) -> str:
    return f"{OPEN.format(path)}\n{body}\n{CLOSE}\n"


def _files(text: str) -> dict[str, str]:
    r = parse_implementer_response(text)
    assert isinstance(r, ImplementerResult), r
    return dict(r.files)


# ── markers inside a line are content ────────────────────────────────────────

IN_STRING_TEST = (
    "def test_markers_in_a_reply():\n"
    f"    reply = (f\"{OPEN.format('tests/test_a.py')}\\n\"\n"
    "             f\"assert True\\n\"\n"
    f"             f\"{CLOSE}\\n\")\n"
    "    assert 'assert True' in reply\n"
)


def test_markers_in_a_string_literal_do_not_split_the_file():
    """The live case: one file comes back whole and no junk path appears."""
    files = _files(_block("tests/test_quoted.py", IN_STRING_TEST))
    assert files == {"tests/test_quoted.py": IN_STRING_TEST.strip()}


def test_a_marker_in_prose_does_not_swallow_the_next_file():
    """spec_74269dcd attempt 2: `<<<FILE: ...>>>` mid-sentence opened a block
    that ran to the next END_FILE and took thinking.py with it."""
    text = (f"- Emit each file as {OPEN.format('...')}, never as edits.\n\n"
            + _block("src/pkg/thinking.py", "X = 1")
            + _block("tests/test_quoted.py", IN_STRING_TEST))
    r = parse_implementer_response(text)
    assert [p for p, _ in r.files] == ["src/pkg/thinking.py",
                                       "tests/test_quoted.py"]
    assert r.marker_anomalies == []


def test_a_response_with_only_mid_line_markers_has_no_blocks():
    r = parse_implementer_response(
        f"I would write {OPEN.format('a.py')} x = 1 {CLOSE} here.")
    assert isinstance(r, ParseError)


# ── bracket counts ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("opener, closer", [
    ("<<<<<FILE: a.py>>>", "<<<END_FILE>>>"),        # spec_3521ed7e, spec_6dfd3223
    ("<<<FILE: a.py>>>", "<<<<<<<END_FILE>>>"),      # spec_84484689
    ("<<FILE: a.py>>", "<<END_FILE>>"),
    ("<FILE: a.py>", "<END_FILE>"),
    ("<<<file: a.py>>>", "<<<end_file>>>"),
    ("<<<FILE: a.py>>>\r", "<<<END_FILE>>>\r"),
])
def test_any_bracket_count_on_a_line_of_its_own(opener, closer):
    """Extra brackets used to leave stray `<` in the body; a marker alone on
    its line is unambiguous at any count."""
    assert _files(f"{opener}\nx = 1\n{closer}\n") == {"a.py": "x = 1"}


# ── marker lines inside a file's content ─────────────────────────────────────

FIXTURE = (
    'RESPONSE = """\\\n'
    f"{OPEN.format('pkg/a.py')}\n"
    "x = 1\n"
    f"{CLOSE}\n"
    '"""\n'
    "\n"
    "def test_it():\n"
    "    assert RESPONSE\n"
)


def test_a_complete_block_inside_the_content_stays_content():
    """A parser test's own fixture: the inner pair balances, so the outer
    block ends at its own END_FILE and `pkg/a.py` is never a file."""
    r = parse_implementer_response(
        _block("tests/test_parser.py", FIXTURE) + _block("src/b.py", "y = 2"))
    assert dict(r.files) == {"tests/test_parser.py": FIXTURE.strip(),
                             "src/b.py": "y = 2"}
    assert r.marker_anomalies == []


TEMPLATE = (
    'PROMPT = """\n'
    "    Emit each file like this:\n"
    f"    {OPEN.format('relative/path.py')}\n"
    "    <complete file content>\n"
    f"    {CLOSE}\n"
    '"""\n'
)


def test_marker_lines_indented_deeper_than_the_block_are_content():
    """A prompt template, as prompts.py writes them."""
    assert _files(_block("src/pkg/prompts.py", TEMPLATE)) == {
        "src/pkg/prompts.py": TEMPLATE.strip()}


def test_a_lone_indented_marker_line_is_content_too():
    """Counting every marker line would leave this block one level open."""
    doc = f'"""Open a block with:\n\n    {OPEN.format("path")}\n"""\nX = 1'
    r = parse_implementer_response(
        _block("src/pkg/doc.py", doc) + _block("src/b.py", "y = 2"))
    assert dict(r.files) == {"src/pkg/doc.py": doc, "src/b.py": "y = 2"}
    assert r.marker_anomalies == []


def test_a_response_indented_as_a_whole_still_parses():
    text = ("  " + OPEN.format("a.py") + "\n  x = 1\n  " + CLOSE + "\n"
            "  " + OPEN.format("b.py") + "\n  y = 2\n  " + CLOSE + "\n")
    assert list(_files(text)) == ["a.py", "b.py"]


# ── what the markers cannot settle is said, not guessed silently ─────────────

def test_a_cut_off_file_is_dropped_whole_and_named():
    """spec_4d8f41bf retry 2: executor.py ran out of tokens with its prompt
    templates inside. The old parser cut it at the template's END_FILE and
    made files of `another/file.py` and `relative/path/to/file.ext`."""
    r = parse_implementer_response(
        f"{OPEN.format('src/pkg/prompts.py')}\n{TEMPLATE}\nMORE = 1\n")
    assert isinstance(r, ParseError)
    assert "`src/pkg/prompts.py`" in r.reason
    assert "cut off" in r.reason


def test_a_cut_off_last_file_keeps_the_complete_ones():
    r = parse_implementer_response(
        _block("a.py", "x = 1") + f"{OPEN.format('b.py')}\ny = 2\n")
    assert dict(r.files) == {"a.py": "x = 1"}
    assert len(r.marker_anomalies) == 1 and "`b.py`" in r.marker_anomalies[0]


def test_a_close_with_nothing_open_is_reported():
    r = parse_implementer_response(_block("a.py", "x = 1") + f"tail\n{CLOSE}\n")
    assert dict(r.files) == {"a.py": "x = 1"}
    assert "no FILE block open" in r.marker_anomalies[0]


def test_known_residual_a_forgotten_end_file_takes_the_next_file_with_it():
    """Pinned, not fixed. With `a.py` never closed the markers do not balance,
    and nothing in the text says whether `b.py` is a file or part of a.py's
    content. The block ends at the first END_FILE, as it did before; what is
    new is that the response is flagged, so the feedback can say why b.py is
    missing. Telling the two apart needs a marker the content cannot contain.
    """
    text = f"{OPEN.format('a.py')}\nx = 1\n" + _block("b.py", "y = 2")
    blocks, anomalies = _file_blocks(text)
    assert [p for p, _ in blocks] == ["a.py"]
    assert OPEN.format("b.py") in blocks[0][1]
    assert len(anomalies) == 1 and "do not balance" in anomalies[0]


# ── the other callers ────────────────────────────────────────────────────────

def test_the_reviewer_parser_reads_blocks_the_same_way():
    text = (_block("tests/test_quoted.py", IN_STRING_TEST)
            + "<<<REVIEW>>>\n### Verdict\nPASS\n\n### Verdict Evidence\n"
              "- criterion 1 is covered by the test above\n<<<END_REVIEW>>>\n")
    r = parse_reviewer_response(text)
    assert not isinstance(r, ParseError), r
    assert r.test_files == [("tests/test_quoted.py", IN_STRING_TEST.strip())]


def test_edit_mode_carries_the_anomalies_through():
    raw = _block("a.py", "x = 1") + f"{OPEN.format('b.py')}\ny = 2\n"
    r = code_generation._resolve_edit_mode_response(raw, [])
    assert isinstance(r, ImplementerResult)
    assert [p for p, _ in r.files] == ["a.py"]
    assert len(r.marker_anomalies) == 1


def _feedback(db, monkeypatch, anomalies):
    import yaml
    s = db.create_spec(title="demo", source_md_path="spec.md")
    db.update_spec_status(s.id, d.SpecStatus.EXECUTING, normalized_yaml=yaml.safe_dump(
        {"phases": [{"name": "implement", "role": "implementer",
                     "outputs": ["a.py", "b.py"]}]}))
    spec = db.get_spec(s.id)
    task = db.create_task(spec_id=spec.id, agent="implementer",
                          role="implementer", title="implement")
    captured = {}
    monkeypatch.setattr(core, "_dispose",
                        lambda db_, s_, t, f, **k: captured.setdefault("f", f))

    def no_fetch(*a, **k):
        raise RuntimeError("no fetch")
    monkeypatch.setattr(planning, "_spec_context", no_fetch)
    implementer_stage._route_missing_planned_outputs(db, spec, task, "# spec", ["b.py"], anomalies)
    return captured["f"].feedback


def test_the_missing_file_feedback_names_the_marker_problem(db, monkeypatch):
    """"You did not emit b.py" sends the retry after the wrong fault when the
    file was emitted and lost at a marker."""
    note = "the FILE block for `a.py` (line 1) holds another FILE marker line"
    fb = _feedback(db, monkeypatch, [note])
    assert note in fb
    assert "alone on its line" in fb


def test_the_feedback_says_nothing_about_markers_when_they_paired_up(db, monkeypatch):
    assert "marker" not in _feedback(db, monkeypatch, []).lower().replace(
        "<<<file", "").replace("<<<end_file", "")
