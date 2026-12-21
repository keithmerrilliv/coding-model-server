"""DEV-731: the gate must show the test result, not the build preamble."""
import pytest

from coding_model_autonomous.gate_output import (
    render_for_gate, summarize_test_output,
)

RUN42_TAIL = """\
Test suite 'BridgeLifecycleTests' started on 'My Mac - ElectricSheep (1724)'
Test case 'BridgeLifecycleTests.test_bridge_consume_after_prompt_reset()' passed on 'My Mac - ElectricSheep (1724)' (0.012 seconds)
Test case 'BridgeLifecycleTests.test_exact_once_consumption()' passed on 'My Mac - ElectricSheep (1724)' (0.105 seconds)
Test case 'BridgeLifecycleTests.test_same_instance_reset_consumes_from_start()' passed on 'My Mac - ElectricSheep (1724)' (0.025 seconds)
Test case 'BridgeLifecycleTests.test_window_cap_and_cursor_advance()' passed on 'My Mac - ElectricSheep (1724)' (0.013 seconds)
Test case 'SimulatorTests/clearParticles()' passed on 'My Mac - ElectricSheep (1718)' (1.215 seconds)
** TEST SUCCEEDED **
"""

# The shape that defeated the old gate: thousands of lines of xcodebuild
# boilerplate, then the results. Run 42's first result was at line 6,127.
RUN42_PREAMBLE = (
    "Command line invocation:\n    /Applications/Xcode_26.5.app/.../xcodebuild test\n"
    + "Resolve Package Graph\n"
    + "".join(f"    Target 'Dep{i}' in project 'mlx-swift'\n"
             f"        ➜ Explicit dependency on target 'Dep{i-1}'\n"
             for i in range(3000))
)
RUN42_FULL = RUN42_PREAMBLE + RUN42_TAIL


class TestRun42Regression:
    """The exact failure: a 1.3 MB log whose results are past any head limit."""

    def test_the_old_head_truncation_would_have_shown_nothing(self):
        """Establishes the bug is real before asserting the fix (negative control)."""
        old = RUN42_FULL[:3000]
        assert "TEST SUCCEEDED" not in old
        assert "test_exact_once_consumption" not in old
        assert "Resolve Package Graph" in old      # this is what it DID show

    def test_the_gate_now_leads_with_the_verdict(self):
        out = render_for_gate(RUN42_FULL)
        assert "**TEST SUCCEEDED**" in out
        assert "5 test(s) executed, 0 failed" in out

    def test_every_new_test_name_is_visible(self):
        out = render_for_gate(RUN42_FULL)
        for name in ("test_exact_once_consumption",
                     "test_window_cap_and_cursor_advance",
                     "test_same_instance_reset_consumes_from_start",
                     "test_bridge_consume_after_prompt_reset"):
            assert name in out, name

    def test_the_omission_is_stated_and_the_log_named(self):
        out = render_for_gate(RUN42_FULL, log_path="var/.../test_output.txt")
        assert "earlier line(s) omitted" in out
        assert "var/.../test_output.txt" in out

    def test_the_excerpt_is_the_tail(self):
        out = render_for_gate(RUN42_FULL)
        assert "** TEST SUCCEEDED **" in out.split("```")[-2]


class TestFailures:
    def test_a_failing_run_names_the_failing_cases_not_the_preamble(self):
        log = RUN42_PREAMBLE + (
            "Test case 'BridgeLifecycleTests.test_exact_once_consumption()' "
            "failed on 'My Mac' (0.10 seconds)\n"
            "Test case 'SimulatorTests/clearParticles()' passed on 'My Mac' (1.2 seconds)\n"
            "** TEST FAILED **\n")
        out = render_for_gate(log)
        assert "**TEST FAILED**" in out
        assert "2 test(s) executed, 1 failed" in out
        assert "**Failed:**" in out
        assert "test_exact_once_consumption" in out

    def test_compile_errors_are_surfaced(self):
        log = ("/Users/admin/work/ElectricSheepTests/BridgeLifecycleTests.swift:52:19: "
               "error: call to main actor-isolated initializer\n** BUILD FAILED **\n")
        out = render_for_gate(log)
        assert "**BUILD FAILED**" in out
        assert "**Errors:**" in out
        assert "main actor-isolated initializer" in out

    def test_a_verdict_with_no_roster_says_so(self):
        """A VM that never ran the tests looks exactly like this, and the gate
        must not imply tests were executed."""
        out = render_for_gate("** TEST FAILED **\n")
        assert "no individual test results" in out


class TestOtherFrameworks:
    def test_swift_testing_style(self):
        log = ('✔ Test "cursor advances" passed after 0.1 seconds.\n'
               '✘ Test "cursor resets" failed after 0.2 seconds.\n')
        s = summarize_test_output(log)
        assert s.passed == ["cursor advances"] and s.failed == ["cursor resets"]

    def test_pytest_style(self):
        log = ("FAILED tests/test_a.py::test_one\n"
               "=========== 1 failed, 41 passed in 2.20s ===========\n")
        out = render_for_gate(log)
        assert "tests/test_a.py::test_one" in out
        assert "42 test(s) executed, 1 failed" in out


class TestNoRegression:
    def test_short_output_is_shown_whole_with_no_omission_notice(self):
        out = render_for_gate(RUN42_TAIL)
        assert "omitted" not in out
        assert "Test suite 'BridgeLifecycleTests' started" in out

    def test_empty_output_does_not_claim_a_result(self):
        out = render_for_gate("")
        assert "**No test results found in the output**" in out

    @pytest.mark.parametrize("junk", ["", None, "   \n\n"])
    def test_junk_is_survivable(self, junk):
        assert isinstance(render_for_gate(junk), str)


# ── DEV-774: `swift test` verdicts (Swift Testing run lines, XCTest 'All tests')

RUN49_SWIFT_TEST = """Build complete! (12.3s)
Test Suite 'All tests' started at 2026-09-20 11:39:01.100.
Test Case '-[CentipedeCoreTests.GameTests testShotDestroysSpider]' passed (0.001 seconds).
Test Suite 'All tests' passed at 2026-09-20 11:39:01.400.
\t Executed 20 tests, with 0 failures (0 unexpected) in 0.3 (0.3) seconds
◇ Test run started.
✔ Test "criterion2_emptyFrame" passed after 0.012 seconds.
✔ Test "criterion3_oneMushroomExtent" passed after 0.010 seconds.
✔ Suite OffscreenRendererTests passed after 0.064 seconds.
✔ Test run with 5 tests in 1 suite passed after 0.064 seconds.
✔ Test run with 20 tests in 0 suites passed after 0.001 seconds.
"""


def test_swift_test_output_yields_a_pass_verdict_dev774():
    from coding_model_autonomous.gate_output import render_for_gate, summarize_test_output
    s = summarize_test_output(RUN49_SWIFT_TEST)
    assert s.verdict == "TEST RUN PASSED"
    out = render_for_gate(RUN49_SWIFT_TEST)
    assert out.startswith("### Test result\n\n**TEST RUN PASSED**")
    assert "No framework verdict found" not in out


def test_one_failed_swift_testing_runner_fails_the_verdict_dev774():
    from coding_model_autonomous.gate_output import summarize_test_output
    failed = RUN49_SWIFT_TEST.replace(
        "✔ Test run with 5 tests in 1 suite passed after 0.064 seconds.",
        "✘ Test run with 5 tests in 1 suite failed after 0.064 seconds with 1 issue.")
    assert summarize_test_output(failed).verdict == "TEST RUN FAILED"
    xc_failed = RUN49_SWIFT_TEST.replace("'All tests' passed at", "'All tests' failed at")
    assert summarize_test_output(xc_failed).verdict == "TEST RUN FAILED"


def test_xcodebuild_and_pytest_verdicts_unchanged_dev774():
    from coding_model_autonomous.gate_output import summarize_test_output
    assert summarize_test_output("** TEST SUCCEEDED **\n" + RUN49_SWIFT_TEST).verdict == "TEST SUCCEEDED"
    # DEV-1120: pytest's summary line is now its verdict.
    assert summarize_test_output("=== 3 passed in 0.1s ===\n").verdict == "TEST RUN PASSED"


# ── DEV-984: the JavaScript runners ─────────────────────────────────────────
#
# spec_f66ec284's release gate was headed "No test results found in the
# output". Directly under that heading its own log tail read "Tests 7 passed
# (7)". The summary knew XCTest, swift-testing and pytest only, so for every
# JS or TS target the first line a human read at the last gate contradicted
# the run.

# Verbatim from spec_f66ec284, colour codes included.
VITEST_PASS = (
    "\x1b[1m\x1b[46m RUN \x1b[49m\x1b[22m \x1b[36mv3.2.7 \x1b[39m/work/spec\n\n"
    " \x1b[32m✓\x1b[39m data/projects.test.ts \x1b[2m(\x1b[22m\x1b[2m4 tests\x1b[22m\x1b[2m)\x1b[22m\x1b[32m 2\x1b[2mms\x1b[22m\x1b[39m\n"
    " \x1b[32m✓\x1b[39m components/ProjectCard.test.tsx \x1b[2m(\x1b[22m\x1b[2m3 tests\x1b[22m\x1b[2m)\x1b[22m\x1b[32m 15\x1b[2mms\x1b[22m\x1b[39m\n\n"
    "\x1b[2m Test Files \x1b[22m \x1b[1m\x1b[32m2 passed\x1b[39m\x1b[22m\x1b[90m (2)\x1b[39m\n"
    "\x1b[2m      Tests \x1b[22m \x1b[1m\x1b[32m7 passed\x1b[39m\x1b[22m\x1b[90m (7)\x1b[39m\n"
    "\x1b[2m   Start at \x1b[22m 18:34:54\n"
    "\x1b[2m   Duration \x1b[22m 398ms (transform 40ms, setup 0ms)\n")

VITEST_FAIL = """\
 RUN  v3.2.7 /work/spec

 ❯ data/projects.test.ts (4 tests | 2 failed) 9ms
   ✓ C1: every slug is unique 1ms
   × C2: the first project is this one 4ms
     → expected 'other' to be 'coding-model-server'
   × C4: every link is https and labelled 2ms
 ✓ components/ProjectCard.test.tsx (3 tests) 15ms

⎯⎯⎯⎯⎯⎯⎯ Failed Tests 2 ⎯⎯⎯⎯⎯⎯⎯

 FAIL  data/projects.test.ts > projects > C2: the first project is this one
AssertionError: expected 'other' to be 'coding-model-server'

 Test Files  1 failed | 1 passed (2)
      Tests  2 failed | 5 passed (7)
"""

VITEST_LOAD_ERROR = """\
 RUN  v3.2.7 /work/spec

 FAIL  components/ProjectCard.test.tsx [ components/ProjectCard.test.tsx ]
Error: Failed to resolve import "./ProjectCard"

 Test Files  1 failed | 1 passed (2)
      Tests  4 passed (4)
"""

JEST_FAIL = """\
FAIL src/sum.test.js
  ● sum › adds negative numbers

    expect(received).toBe(expected)

Test Suites: 1 failed, 1 passed, 2 total
Tests:       1 failed, 5 passed, 6 total
Snapshots:   0 total
Time:        0.41 s
"""

JEST_PASS = """\
PASS src/sum.test.js
Test Suites: 1 passed, 1 total
Tests:       6 passed, 6 total
"""

# The shape of spec_96d7e07f: a failing test, then the suite that holds it.
NODE_TAP_FAIL = """\
TAP version 13
# Subtest: Centipede Game Core
    # Subtest: head hit scoring differential vs body hits
    not ok 4 - head hit scoring differential vs body hits
      ---
      type: 'test'
      ...
    # Subtest: reset restores initial conditions
    not ok 12 - reset restores initial conditions
    1..17
not ok 1 - Centipede Game Core
# Subtest: test/enemies.test.js
not ok 2 - test/enemies.test.js
# tests 18
# suites 1
# pass 15
# fail 3
"""


def test_a_green_vitest_run_has_a_verdict_and_counts():
    s = summarize_test_output(VITEST_PASS)
    assert (s.verdict, s.executed, s.n_failed) == ("TEST RUN PASSED", 7, 0)
    out = render_for_gate(VITEST_PASS)
    assert out.startswith(
        "### Test result\n\n**TEST RUN PASSED** — 7 test(s) executed, 0 failed")
    assert "No test results found" not in out


def test_a_red_vitest_run_names_what_failed():
    s = summarize_test_output(VITEST_FAIL)
    assert (s.verdict, s.executed, s.n_failed) == ("TEST RUN FAILED", 7, 2)
    assert s.failed == ["C2: the first project is this one",
                        "C4: every link is https and labelled"]
    out = render_for_gate(VITEST_FAIL)
    assert "**TEST RUN FAILED** — 7 test(s) executed, 2 failed" in out
    assert "- `C2: the first project is this one`" in out


def test_a_test_file_that_fails_to_load_fails_the_run():
    """No test failed; one never ran. Reading only the Tests line calls this
    4 of 4 green."""
    s = summarize_test_output(VITEST_LOAD_ERROR)
    assert s.verdict == "TEST RUN FAILED"
    assert (s.executed, s.n_failed) == (4, 0)


def test_jest_summaries():
    s = summarize_test_output(JEST_FAIL)
    assert (s.verdict, s.executed, s.n_failed) == ("TEST RUN FAILED", 6, 1)
    assert s.failed == ["sum › adds negative numbers"]
    s = summarize_test_output(JEST_PASS)
    assert (s.verdict, s.executed, s.n_failed) == ("TEST RUN PASSED", 6, 0)


def test_node_test_tap_names_the_tests_before_the_files():
    s = summarize_test_output(NODE_TAP_FAIL)
    assert (s.verdict, s.executed, s.n_failed) == ("TEST RUN FAILED", 18, 3)
    assert s.failed == ["head hit scoring differential vs body hits",
                        "reset restores initial conditions",
                        "Centipede Game Core"]


def test_failures_the_log_counts_but_does_not_name_are_still_counted():
    text = " Test Files  1 failed (1)\n      Tests  3 failed | 1 passed (4)\n"
    s = summarize_test_output(text)
    assert (s.n_failed, s.failed, s.unnamed_failed) == (3, [], 3)
    out = render_for_gate(text)
    assert "4 test(s) executed, 3 failed" in out
    assert "3 the output counts but does not name" in out


def test_a_vitest_run_that_collected_nothing_is_not_a_pass():
    """DEV-104: "Test Files  no tests" must not read as a successful run."""
    s = summarize_test_output(" RUN  v3.2.7 /work\n\n Test Files  no tests\n"
                              "      Tests  no tests\n")
    assert s.verdict is None and s.executed == 0
    assert "No test results found" in render_for_gate(" Test Files  no tests\n")


def test_the_other_frameworks_read_as_they_did():
    """A pytest or xcodebuild log never reaches the JS parsers."""
    s = summarize_test_output("FAILED tests/t.py::test_a\n"
                              "=== 1 failed, 3 passed in 0.1s ===\n")
    # DEV-1120: the pytest summary line is the verdict.
    assert (s.verdict, s.executed, s.failed) == ("TEST RUN FAILED", 4, ["tests/t.py::test_a"])
    assert summarize_test_output(RUN42_TAIL).verdict == "TEST SUCCEEDED"
