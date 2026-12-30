"""A `### path` header joined to the end of a sentence (DEV-1208).

Muse Glimmer 1.5 opens with a one-line note in a message of its own, and
llama.cpp puts the next message straight after it with no line break. Ten of its
golden set v2 answers lost the first file's edits to that."""
from coding_model_autonomous.apply_edits import parse_edit_blocks, resolve_edits

A, B = "LLab Shared/Generator/LSystem.h", "src/b.py"
EDIT = "<<<<<<< SEARCH\nold\n=======\nnew\n>>>>>>> REPLACE\n"


def _paths(text, known=(A, B)):
    parsed = parse_edit_blocks(text, set(known) if known is not None else None)
    return [(f.path, len(f.blocks)) for f in parsed.files], len(parsed.malformed)


def test_the_edits_after_a_joined_header_reach_their_file():
    text = f"Applying the edits and the exact test file.### {A}\n{EDIT}\n{EDIT}### {B}\n{EDIT}"
    assert _paths(text) == ([(A, 2), (B, 1)], 0)
    parsed = parse_edit_blocks(text, {A, B})
    assert len(parsed.repaired) == 1 and A in parsed.repaired[0]


def test_the_edit_is_applied():
    out = resolve_edits([], f"Fixing `x`.### `{B}`\n{EDIT}", {B: "old\n"})
    assert out.files == [(B, "new\n")] and not out.errors


def test_a_joined_header_takes_over_from_the_file_before_it():
    """Read as prose, it sent its edit to the file above."""
    assert _paths(f"### {A}\n{EDIT}That was wrong; again:### {B}\n{EDIT}") == ([(A, 1), (B, 1)], 0)


def test_it_must_name_a_file_that_exists():
    assert _paths(f"See the note.### src/unknown.py\n{EDIT}") == ([], 1)
    assert _paths(f"See the note.### {B}\n{EDIT}", known=None) == ([], 1)


def test_it_must_be_followed_by_an_edit():
    """A path mentioned in prose does not redirect the edits below it."""
    text = f"### {A}\nThe same rule as in section.### {B}\nstill about the header file\n{EDIT}"
    assert _paths(text) == ([(A, 1)], 0)


def test_the_text_of_an_edit_is_never_read_as_a_header():
    body = f"x = 'note.### {B}\n"
    text = f"### {A}\n<<<<<<< SEARCH\n{body}=======\n{body}y\n>>>>>>> REPLACE\n"
    parsed = parse_edit_blocks(text, {A, B})
    assert [f.path for f in parsed.files] == [A] and not parsed.repaired
