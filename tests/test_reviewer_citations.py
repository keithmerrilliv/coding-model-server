"""DEV-711: an evidence trail that does not resolve is not evidence.

On run 41 the reviewer wrote `tests/test_slice9_review.py` into a SWIFT
repository — six print statements and a comment explaining that the real tests
are in GameTests.swift — and then cited that file ten times, once per
acceptance criterion, for tests it does not contain.

The verdict was correct and the evidence was fabricated. That is the dangerous
shape: a wrong verdict gets caught by a red suite, a wrong citation gets caught
by nobody. DEV-513 made the gate header name test counts; this is the same
guarantee one level down.
"""

from coding_model_autonomous.executor import (
    REVIEWER_SYSTEM_PROMPT,
    _unresolvable_citations,
    parse_reviewer_response,
)

# Verbatim from run 41.
PLACEHOLDER = '''# Review notes - actual tests are XCTest in Tests/CentipedeCoreTests/GameTests.swift
# This placeholder exists because the orchestrator expects test files under tests/
print("Slice 9 acceptance criteria reviewed via static analysis")
print("- Spider.pointsNear=900, Spider.pointsMid=600 defined")
'''

REAL_PY = '''import pytest

def test_scores_by_distance():
    assert score(4) == 900

def test_shot_destroys_spider():
    assert destroyed is True
'''

REAL_SWIFT = '''import XCTest

final class GameTests: XCTestCase {
    func testSpiderScoredNearBand() { XCTAssertEqual(g.score, 900) }
    func testShotDestroysSpiderForPoints() { XCTAssertTrue(g.hit) }
}
'''


def test_run_41s_citation_is_unresolvable():
    bad = _unresolvable_citations(
        "- Shooting scores by distance -> "
        "tests/test_slice9_review.py::testSpiderScoredNearBand\n"
        "- amended -> tests/test_slice9_review.py::testShotDestroysSpiderForPoints",
        [("tests/test_slice9_review.py", PLACEHOLDER)])
    assert bad == ["tests/test_slice9_review.py::testSpiderScoredNearBand",
                   "tests/test_slice9_review.py::testShotDestroysSpiderForPoints"]


def test_a_real_pytest_citation_resolves():
    """Negative control."""
    assert _unresolvable_citations(
        "- criterion 1 -> tests/test_x.py::test_scores_by_distance",
        [("tests/test_x.py", REAL_PY)]) == []


def test_a_real_swift_citation_resolves():
    assert _unresolvable_citations(
        "- criterion 1 -> Tests/CoreTests/GameTests.swift::testSpiderScoredNearBand",
        [("Tests/CoreTests/GameTests.swift", REAL_SWIFT)]) == []


def test_a_file_the_reviewer_did_not_write_is_not_judged():
    """DEV-630: unknown is not wrong. An existing suite is not ours to resolve."""
    assert _unresolvable_citations(
        "- criterion 1 -> Tests/CoreTests/GameTests.swift::testSomethingElse",
        [("tests/test_mine.py", REAL_PY)]) == []


def test_no_written_files_means_no_finding():
    assert _unresolvable_citations("- c -> a.py::test_b", []) == []


# ── end to end through the parser ──────────────────────────────────────────

def _review(evidence, path, content):
    return parse_reviewer_response(
        f"<<<FILE: {path}>>>\n{content}<<<END_FILE>>>\n"
        "<<<REVIEW>>>\n"
        "## Code Review\n### Issues Found\n- none\n"
        "### Verdict\nPASS\n"
        f"### Verdict Evidence\n{evidence}\n"
        "<<<END_REVIEW>>>\n")


def test_a_fabricated_trail_downgrades_the_verdict():
    res = _review("- c1 -> tests/t.py::testNotThere", "tests/t.py", PLACEHOLDER)
    assert res.verdict == "FAIL"
    assert "does not define that test" in res.review_md
    assert "DEV-711" in res.review_md


def test_a_resolvable_trail_keeps_its_pass():
    """Negative control: the guard must not cost a correct reviewer an attempt."""
    res = _review("- c1 -> tests/t.py::test_scores_by_distance",
                  "tests/t.py", REAL_PY)
    assert res.verdict == "PASS"
    assert "DEV-711" not in res.review_md


# ── DEV-983: tests named by a free-text title (vitest, jest, node:test) ────
#
# On spec_f66ec284 the reviewer wrote PASS with a complete evidence block and
# the guard turned it into FAIL. The cited name was read as `\w+`, so
# `x.test.ts::C1: every slug is unique` became the test `C1`, which no file
# defines; and `.tsx` was not a cited extension, so three of the seven
# citations were never looked at.

PROJECTS_TS = '''import { describe, it, expect } from "vitest";

describe("projects", () => {
  it("C1: every slug is unique", () => { expect(slugs.size).toBe(n); });
  it("C4: every link is https and labelled", () => {});
  it("doesn't repeat a link", () => {});
});
'''

CARD_TSX = '''import { render } from "@testing-library/react";

test('C5: renders each link as an external anchor, in order', () => {
  render(<ProjectCard project={p} />);
});
it.skip(`C6: renders no anchor for a project without links`, () => {});
'''

JS_FILES = [("data/projects.test.ts", PROJECTS_TS),
            ("components/ProjectCard.test.tsx", CARD_TSX)]


def test_a_title_with_a_colon_and_spaces_resolves():
    """The live case, verbatim from the review."""
    assert _unresolvable_citations(
        "- C1: every slug unique → data/projects.test.ts::C1: every slug is unique\n"
        "- C4: all links https → data/projects.test.ts::C4: every link is https and labelled",
        JS_FILES) == []


def test_a_tsx_citation_is_judged():
    """It was never extracted, so a right one and a wrong one read the same."""
    assert _unresolvable_citations(
        "- C5 → components/ProjectCard.test.tsx::C5: renders each link as an "
        "external anchor, in order", JS_FILES) == []
    assert _unresolvable_citations(
        "- C7 → components/ProjectCard.test.tsx::C7: renders no anchor for an "
        "empty links list", JS_FILES) == [
            "components/ProjectCard.test.tsx::C7: renders no anchor for an "
            "empty links list"]


def test_a_title_the_file_does_not_declare_still_fails():
    """The guard has to keep firing on the thing it exists for."""
    assert _unresolvable_citations(
        "- C2 → data/projects.test.ts::C2: the first project is this one",
        JS_FILES) == ["data/projects.test.ts::C2: the first project is this one"]


def test_a_label_alone_points_at_the_test_it_heads():
    """`C1` heads exactly one declared title, so it names that test (DEV-1087:
    six correct reviews cited `file::S1`, `file::J1` and were failed). A
    label no title carries still fails, and `C1` is not `C10`."""
    assert _unresolvable_citations(
        "- C1 → data/projects.test.ts::C1", JS_FILES) == []
    assert _unresolvable_citations(
        "- C9 → data/projects.test.ts::C9", JS_FILES) == [
            "data/projects.test.ts::C9"]
    assert _unresolvable_citations(
        "- C10 → data/projects.test.ts::C10", JS_FILES) == [
            "data/projects.test.ts::C10"]


def test_the_ways_a_reviewer_writes_a_title_down():
    for evidence in (
        "- C1 → `data/projects.test.ts::C1: every slug is unique`",
        "- C1 → data/projects.test.ts::\"C1: every slug is unique\"",
        "- C1 → data/projects.test.ts::it(\"C1: every slug is unique\")",
        "- C1 → data/projects.test.ts::C1: every slug is unique (7 of 7 green)",
        "- → data/projects.test.ts::doesn't repeat a link",
        "- C6 → components/ProjectCard.test.tsx::C6: renders no anchor for a "
        "project without links",
    ):
        assert _unresolvable_citations(evidence, JS_FILES) == [], evidence


def test_two_citations_on_one_line_are_both_judged():
    """spec_cc903a48 wrote `…::test('a') AND …::test('b')`."""
    assert _unresolvable_citations(
        "- → data/projects.test.ts::it('C1: every slug is unique') AND "
        "data/projects.test.ts::it('C9: not a test')", JS_FILES) == [
            "data/projects.test.ts::C9: not a test"]


def test_an_identifier_must_match_whole():
    assert _unresolvable_citations(
        "- c -> tests/test_x.py::test_scores_by (see above)",
        [("tests/test_x.py", REAL_PY)]) == ["tests/test_x.py::test_scores_by"]
    assert _unresolvable_citations(
        "- c -> tests/test_x.py::test_scores_by_distance (see above)",
        [("tests/test_x.py", REAL_PY)]) == []


def test_a_swift_citation_that_names_no_function_is_not_judged():
    """`File.swift::@Suite("…") struct X` points at a suite. The old pattern
    never matched it, and reading the name to the end of the line must not
    turn it into a finding (spec_1b927743)."""
    assert _unresolvable_citations(
        '- c -> Tests/CoreTests/GameTests.swift::@Suite("Game") struct GameTests',
        [("Tests/CoreTests/GameTests.swift", REAL_SWIFT)]) == []


def test_a_review_of_sentence_titled_tests_keeps_its_pass():
    res = _review(
        "- C1 → data/projects.test.ts::C1: every slug is unique\n"
        "- C4 → data/projects.test.ts::C4: every link is https and labelled",
        "data/projects.test.ts", PROJECTS_TS)
    assert res.verdict == "PASS"
    assert "DEV-711" not in res.review_md


# ── the belief that caused it ──────────────────────────────────────────────

def test_the_prompt_no_longer_demands_tests_slash_universally():
    assert "ALWAYS place test files\n    under a `tests/`" not in REVIEWER_SYSTEM_PROMPT


def test_the_prompt_tells_swift_reviewers_where_tests_go():
    assert "SwiftPM" in REVIEWER_SYSTEM_PROMPT
    assert "swift_test" in REVIEWER_SYSTEM_PROMPT


def test_the_prompt_does_not_assert_one_swift_layout():
    """Electric Sheep is an Xcode project: its tests live at the repo root in
    `ElectricSheepTests/`, NOT under `Tests/`. The first wording of this
    guidance asserted the SwiftPM layout as if it were universal, which would
    have pointed the reviewer at a directory the Xcode target does not
    contain — the DEV-601 failure mode, from the guidance meant to prevent it.
    """
    assert "do NOT guess one" in REVIEWER_SYSTEM_PROMPT
    assert "plan's declared output path always wins" in REVIEWER_SYSTEM_PROMPT


def test_the_prompt_forbids_a_placeholder():
    assert "NEVER write a placeholder file" in REVIEWER_SYSTEM_PROMPT


def test_the_prompt_says_to_extend_an_existing_test_file():
    assert "EXISTING test file" in REVIEWER_SYSTEM_PROMPT


# ── DEV-1009: `Suite.test` and pytest `Class::test` citations ───────────────

_SWIFT_SUITES = """\
import Testing
@testable import CentipedeHost

@Suite struct GamepadMapTests {
    @Test func insideTheDeadZoneIsRest() {}
}

@Suite struct GamepadInputTests {
    @Test func aHeldStickMovesEveryTick() {}
}
"""
_SWIFT_PATH = "Tests/CentipedeHostTests/GamepadTests.swift"


def test_a_suite_dot_test_citation_resolves():
    body = (f"- T1 → {_SWIFT_PATH}::GamepadMapTests.insideTheDeadZoneIsRest\n"
            f"- T2 → {_SWIFT_PATH}::GamepadInputTests.aHeldStickMovesEveryTick\n"
            f"- bare → {_SWIFT_PATH}::insideTheDeadZoneIsRest (still fine)\n")
    assert _unresolvable_citations(body, [(_SWIFT_PATH, _SWIFT_SUITES)]) == []


def test_a_dotted_citation_with_an_undeclared_test_or_suite_is_still_flagged():
    body = (f"- {_SWIFT_PATH}::GamepadMapTests.noSuchTest\n"
            f"- {_SWIFT_PATH}::NoSuchSuite.insideTheDeadZoneIsRest\n")
    bad = _unresolvable_citations(body, [(_SWIFT_PATH, _SWIFT_SUITES)])
    assert len(bad) == 2
    assert any("noSuchTest" in b for b in bad) and any("NoSuchSuite" in b for b in bad)


def test_a_pytest_class_citation_resolves():
    src = "class TestGrid:\n    def test_edge(self):\n        pass\n"
    path = "tests/test_grid.py"
    assert _unresolvable_citations(f"- {path}::TestGrid::test_edge\n", [(path, src)]) == []
    assert _unresolvable_citations(f"- {path}::TestGrid.test_edge\n", [(path, src)]) == []
    assert len(_unresolvable_citations(f"- {path}::TestOther::test_edge\n", [(path, src)])) == 1


def test_the_dev947_review_resolves():
    """spec_e3c3979a's real evidence block: ten Suite.test citations, all real."""
    from pathlib import Path
    spec = Path(__file__).resolve().parents[1] / "var/tasks_db/specs/spec_e3c3979a"
    report, tests = spec / "review_report.md", spec / _SWIFT_PATH
    if not (report.exists() and tests.exists()):
        import pytest
        pytest.skip("spec_e3c3979a's archive is not on this machine")
    # The saved report ends with the guard's own downgrade note, which quotes
    # the truncated names; only the reviewer's evidence lines are judged.
    body = report.read_text().split("### Verdict Evidence", 1)[1]
    body = body.split("**[orchestrator guard]**", 1)[0]
    assert _unresolvable_citations(body, [(_SWIFT_PATH, tests.read_text())]) == []


# ── DEV-1022: vitest/jest's `Suite > test` citation form ─────────────────────

SUITE_FILE = '''
describe("C1 cursor paging equivalence", () => {
  it("reads same issues in same order as DC sync across 4 token pages", async () => {});
});
describe("Outer", () => {
  describe('Inner suite', () => {
    test("nested case", () => {});
  });
});
'''


def _suite_unresolved(evidence: str) -> list[str]:
    return _unresolvable_citations(evidence, [("src/x.test.ts", SUITE_FILE)])


def test_a_suite_qualified_vitest_citation_resolves():
    """spec_4779f143: the reviewer cited tests the way vitest prints them."""
    assert _suite_unresolved(
        "- C1 → src/x.test.ts::C1 cursor paging equivalence > reads same issues "
        "in same order as DC sync across 4 token pages") == []


def test_nested_suites_resolve():
    assert _suite_unresolved("- src/x.test.ts::Outer > Inner suite > nested case") == []


def test_a_real_suite_does_not_excuse_a_missing_test():
    assert _suite_unresolved(
        "- src/x.test.ts::C1 cursor paging equivalence > a test nobody wrote") != []


def test_an_unknown_suite_does_not_resolve():
    assert _suite_unresolved("- src/x.test.ts::No such suite > nested case") != []


# ── DEV-1063: a quoted title after the suite name ────────────────────────────

def test_a_quoted_title_after_a_suite_resolves():
    """spec_3abf619d: `Suite > "title"`, the quotes around the title only."""
    assert _suite_unresolved(
        '- C1 → src/x.test.ts::Outer > Inner suite > "nested case"') == []
    assert _suite_unresolved(
        "- C1 → src/x.test.ts::C1 cursor paging equivalence > 'reads same issues "
        "in same order as DC sync across 4 token pages'") == []


def test_quoted_suite_names_resolve():
    assert _suite_unresolved(
        '- src/x.test.ts::"Outer" > "Inner suite" > "nested case"') == []


def test_a_quoted_title_nobody_wrote_is_still_reported():
    assert _suite_unresolved(
        '- src/x.test.ts::Outer > Inner suite > "a test nobody wrote"') != []


def test_a_quoted_title_under_an_unknown_suite_is_still_reported():
    assert _suite_unresolved(
        '- src/x.test.ts::No such suite > "nested case"') != []
