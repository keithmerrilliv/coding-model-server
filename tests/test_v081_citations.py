"""A review's evidence may spell a test's name its own way, and may not invent one (DEV-1208)."""
import pytest

from coding_model_autonomous.parsers import _unresolvable_citations

VITEST = """
describe('noun-phrase subjects', () => {
  it.each(bad)('rejects: %s', (s) => {});
});
describe('other suite', () => {
  it('S1: clean passed attack is complied, not an escape', () => {});
  it('C1: reports insecure-context, not absent', () => {});
  it('R-V1: parent with className only', () => {});
});
"""
SWIFT = """
@Suite struct GamepadMapTests {
    @Test func insideTheDeadZoneIsRest() {}
}
"""


def _bad(path, content, cited):
    return _unresolvable_citations(f"- C9: it works → {path}::{cited}\n", [(path, content)])


@pytest.mark.parametrize("cited", [
    "test_S1_clean_passed_attack_is_complied_not_an_escape",
    "noun-phrase subjects rejects: %s",
    "noun-phrase subjects rejects: %s / accepts: %s",
    "test_C1_reports_insecure-context_not_absent",
    "R-V1..R-I14",
])
def test_a_respelled_title_resolves(cited):
    assert _bad("src/a.test.ts", VITEST, cited) == []


@pytest.mark.parametrize("cited", [
    "no such suite rejects: %s",            # a short title behind an undeclared suite
    "test_S7_something_nobody_wrote",       # a label the file does not have
    "test_clean_attack",                    # some of a title's words
    "handles every input correctly",
])
def test_an_invented_title_still_fails(cited):
    assert _bad("src/a.test.ts", VITEST, cited)


def test_a_whole_swift_suite_may_be_cited_and_an_invented_one_may_not():
    assert _bad("Tests/ATests.swift", SWIFT, "GamepadMapTests") == []
    assert _bad("Tests/ATests.swift", SWIFT, "GamepadSpeedTests")
