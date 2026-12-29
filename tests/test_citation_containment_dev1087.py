"""DEV-1087: reviewers write a citation as prose, and the guard read every new
phrasing as a fabricated test. 17 correct PASSes were downgraded across the
reviewer eval, every one on a good case, and the guard caught no bad case
the reviewer had passed.

When a citation cannot be parsed down to one declared name, the guard now
asks whether it contains one: a whole declared title, or a case label that
heads a declared test or case. A parametrized test's title is declared, a
suite's bare name points at the suite, and vitest's `›` is a separator.

Each form still has to fail when it names nothing the file declares.
"""

from coding_model_autonomous.executor import _unresolvable_citations

PATH = "src/x.test.ts"
FILE = '''
describe('citations checked against what was retrieved', () => {
  it('refuses a product that was not retrieved', () => {});
  it('refuses a field the retrieved product has no data for', () => {});
  it('J1: describes strings with their length bounds', () => {});
  it('S4: a clean output the firewall rejected is a false positive', () => {});
});
describe('ancestors of the figure', () => {
  it.each([
    ['opacity', 0],
    ['transform', fn()],
  ])('refuses %s on an ancestor', (prop) => {});
});
describe('C2: refuses hosts', () => {
  it('a look-alike host', () => {});
});
'''

RULE_PATH = "tools/eslint-rules/no-style.test.ts"
RULE_FILE = '''
import { RuleTester } from 'eslint';
const tester = new RuleTester();
tester.run('no-style', rule, {
  valid: [
    { name: 'V1: a parent laid out with a class', code: 'a' },
    { name: 'V2: a style on a sibling', code: 'b' },
  ],
  invalid: [
    { name: 'O1: a styled parent', code: 'c', errors: [{ messageId: 'x' }] },
    { name: 'O2: a styled grandparent', code: 'd', errors: [{ messageId: 'x' }] },
  ],
});
'''


def _unresolved(evidence: str, path: str = PATH, content: str = FILE) -> list[str]:
    return _unresolvable_citations(evidence, [(path, content)])


# ── several titles on one line ───────────────────────────────────────────────

def test_titles_joined_with_plus_resolve():
    """spec_1e14b149."""
    assert _unresolved(
        f"- C5 → {PATH}::citations checked against what was retrieved > refuses "
        "a product that was not retrieved + refuses a field the retrieved "
        "product has no data for") == []


def test_titles_joined_with_a_semicolon_resolve():
    """spec_b70ccff8: `Suite > title; and ::Suite > title`."""
    assert _unresolved(
        f"- C3 → {PATH}::citations checked against what was retrieved > refuses "
        "a product that was not retrieved; and ::ancestors of the figure > "
        "refuses %s on an ancestor") == []


def test_a_title_nobody_wrote_still_fails_among_prose():
    assert _unresolved(
        f"- C5 → {PATH}::citations checked against what was retrieved > refuses "
        "a product nobody asked for + refuses a made-up field") != []


# ── a case label with its title reworded ─────────────────────────────────────

def test_a_label_without_its_colon_resolves():
    """spec_bc89e75f: `J1 describes …` for `J1: describes …`."""
    assert _unresolved(
        f"- C1 → {PATH}::J1 describes strings with their length bounds") == []


def test_a_label_with_the_reviewers_own_ellipsis_resolves():
    """spec_3c52c996."""
    assert _unresolved(f"- C4 → {PATH}::S4: a clean output the firewall rejected...") == []


def test_a_label_the_file_does_not_declare_still_fails():
    assert _unresolved(f"- C1 → {PATH}::J7 describes a number") != []


def test_a_suites_label_does_not_vouch_for_a_missing_test():
    """`C2` heads a suite, not a test: a suite that exists names no test."""
    assert _unresolved(f"- C2 → {PATH}::C2 a test nobody wrote") != []


# ── case tables ─────────────────────────────────────────────────────────────

def test_a_range_of_case_labels_resolves():
    """spec_ff00826e: `V1 through V6 (…)`, `O1,O2 (…)`."""
    assert _unresolved(
        f"- C1 → {RULE_PATH}::V1 through V2 (valid RuleTester cases assert zero errors)\n"
        f"- C2 → {RULE_PATH}::O1,O2 (invalid cases expect messageId 'x')",
        RULE_PATH, RULE_FILE) == []


def test_quoted_case_labels_resolve():
    """spec_ea9a216b."""
    assert _unresolved(
        f'- C1 → {RULE_PATH}::valid cases "V1", "V2" — RuleTester asserts zero errors',
        RULE_PATH, RULE_FILE) == []


def test_case_labels_the_table_does_not_have_still_fail():
    assert _unresolved(
        f"- C1 → {RULE_PATH}::V7 through V9 (valid cases)", RULE_PATH, RULE_FILE) != []


# ── parametrized titles, suite pointers, vitest's arrow ──────────────────────

def test_a_parametrized_title_is_declared():
    """spec_9f716030: `it.each([...])('refuses %s on an ancestor', …)`."""
    assert _unresolved(
        f"- C3 → {PATH}::ancestors of the figure > refuses %s on an ancestor") == []


def test_vitests_arrow_separates_a_suite_from_its_test():
    assert _unresolved(
        f"- C3 → {PATH}::ancestors of the figure › refuses %s on an ancestor") == []
    assert _unresolved(
        f"- C3 → {PATH}::ancestors of the figure › refuses nothing at all") != []


def test_a_suites_bare_name_points_at_the_suite():
    """As `describe('Suite')` does; with a count after it too."""
    assert _unresolved(f"- C1 → {PATH}::ancestors of the figure") == []
    assert _unresolved(f"- C1 → {PATH}::ancestors of the figure (2 cases)") == []


def test_a_suite_nobody_wrote_still_fails():
    assert _unresolved(f"- C1 → {PATH}::descendants of the figure (2 cases)") != []


# ── what still fails, by design ──────────────────────────────────────────────

def test_a_short_title_inside_prose_is_not_a_citation():
    """A title under three words turns up in prose by chance."""
    short = "describe('s', () => { it('works', () => {}); });"
    assert _unresolved(f"- C1 → {PATH}::it works on every input", PATH, short) != []


def test_a_snake_cased_title_resolves_when_every_word_matches():
    """spec_cc903a48-r1 cited `test_1_Core_loads_pure` for `1. Core loads
    pure`. DEV-1087 refused it, as a renaming. DEV-1208 reversed that: Muse
    Glimmer cites this way as a rule, and lost 7 of 20 correct PASSes to it
    and its like. The words must all be there, in order."""
    node = "test('1. Core loads pure', () => {});"
    path = "test/core.test.js"
    assert _unresolved(f"- C1 → {path}::test_1_Core_loads_pure", path, node) == []
    assert _unresolved(f"- C1 → {path}::test_2_Core_loads_pure", path, node) != []
    assert _unresolved(f"- C1 → {path}::test_1_Core_runs_pure", path, node) != []
