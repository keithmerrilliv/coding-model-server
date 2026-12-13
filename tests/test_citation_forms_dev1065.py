"""DEV-1065: three ways a reviewer cites a real vitest test that the citation
guard read as fabricated, each turning a correct PASS into a FAIL.

- the criterion label moved from the title to the front of the line
  (`- M1 → file::Suite > "title"` for `it('M1: title')`, spec_672b2f16);
- a closing quote kept on the reported title, so prose after it could fail
  the citation on its own;
- a whole `describe('Suite')` cited with a count after it, or with
  `::it('title')` inside it (spec_1e14b149).

Each still has to report a citation that names nothing the file declares.
"""

from coding_model_autonomous.executor import _unresolvable_citations

PATH = "src/x.test.tsx"
FILE = '''
describe('MascotGuard layout', () => {
  it('M1: a square still renders at the requested width', () => {});
  it('M2 - a non-square still keeps its aspect ratio', () => {});
  it("an unlabelled title", () => {});
});
describe('citations checked against what was retrieved', () => {
  it('accepts a made-up product id when there is nothing to check it against', () => {});
  it.each(['a', 'b'])('refuses %s', () => {});
});
describe("it doesn't move", () => {
  it("keeps the mascot still", () => {});
});
'''


def _unresolved(evidence: str) -> list[str]:
    return _unresolvable_citations(evidence, [(PATH, FILE)])


# ── the criterion label at the front of the line ─────────────────────────────

def test_a_title_cited_without_its_label_resolves():
    assert _unresolved(
        f'- M1 → {PATH}::MascotGuard layout > '
        '"a square still renders at the requested width"') == []


def test_a_dash_label_is_a_label_too():
    assert _unresolved(
        f'- M2 → {PATH}::MascotGuard layout > '
        '"a non-square still keeps its aspect ratio"') == []


def test_a_title_cited_without_its_label_resolves_with_no_line_label():
    assert _unresolved(
        f'- {PATH}::a square still renders at the requested width') == []


def test_the_line_label_must_be_the_titles_label():
    """`M2 →` cannot be answered by the test labelled M1."""
    assert _unresolved(
        f'- M2 → {PATH}::MascotGuard layout > '
        '"a square still renders at the requested width"') == [
            f"{PATH}::a square still renders at the requested width"]


def test_a_title_nobody_wrote_is_still_reported_under_a_label():
    assert _unresolved(
        f'- M1 → {PATH}::MascotGuard layout > "a test nobody wrote"') == [
            f"{PATH}::a test nobody wrote"]


def test_the_full_labelled_title_still_resolves():
    assert _unresolved(
        f'- M1 → {PATH}::MascotGuard layout > '
        '"M1: a square still renders at the requested width"') == []


# ── the closing quote ───────────────────────────────────────────────────────

def test_prose_after_a_quoted_title_does_not_fail_it():
    assert _unresolved(
        f'- {PATH}::MascotGuard layout > "an unlabelled title" '
        '(covers the empty case)') == []


def test_a_reported_title_loses_its_closing_quote():
    assert _unresolved(
        f'- {PATH}::MascotGuard layout > "nothing like this"') == [
            f"{PATH}::nothing like this"]


def test_an_apostrophe_does_not_end_a_quoted_title():
    assert _unresolved(
        f"- {PATH}::\"it doesn't move\" > 'keeps the mascot still'") == []


# ── `describe('Suite')` citations ───────────────────────────────────────────

def test_a_describe_with_a_count_after_it_is_left_alone():
    assert _unresolved(
        f"- C5 → {PATH}::describe('citations checked against what was "
        "retrieved') 6 tests covering each code path") == []


def test_a_describe_with_an_each_table_after_it_is_left_alone():
    assert _unresolved(
        f"- C1 → {PATH}::describe('citations checked against what was "
        "retrieved') it.each 2 cases") == []


def test_a_describe_with_nothing_after_it_is_left_alone():
    assert _unresolved(f'- {PATH}::describe("MascotGuard layout")') == []


def test_a_describe_the_file_does_not_declare_is_reported():
    assert _unresolved(
        f"- {PATH}::describe('no such suite') 4 tests") != []


def test_an_it_inside_a_describe_resolves():
    assert _unresolved(
        f"- C4 → {PATH}::describe('citations checked against what was "
        "retrieved')::it('accepts a made-up product id when there is nothing "
        "to check it against')") == []


def test_a_test_after_a_describe_and_an_arrow_resolves():
    assert _unresolved(
        f"- {PATH}::describe('MascotGuard layout') > \"an unlabelled title\""
    ) == []


def test_an_it_nobody_wrote_inside_a_describe_is_reported():
    assert _unresolved(
        f"- {PATH}::describe('MascotGuard layout')::it('a test nobody wrote')"
    ) == [f"{PATH}::a test nobody wrote"]
