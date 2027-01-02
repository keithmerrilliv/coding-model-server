"""The C-family pack: C, C++, Objective-C and Objective-C++.

Detection, and counting tests. C++ is tested with CMake and CTest on this host
(ctest_run.py), Objective-C with the Swift code it lives beside.

It opts into no design rule: a header holds many types and is named for none
of them in particular (LLab's `LSystem.h` declares `NodeType`, `Texture`,
`Node` and `LSystem`), so the one-type-per-file completeness rule would ask
for files the design must not have (DEV-831).
"""
from __future__ import annotations

import re

from .base import LanguagePack

# What XCTest runs: an instance method that returns nothing, takes nothing and
# is named test…. A declaration in an @interface ends in a semicolon and is not
# a second test (DEV-1226).
_XCTEST_METHOD_RE = re.compile(
    r"^[ \t]*-[ \t]*\([ \t]*void[ \t]*\)[ \t]*test\w*[ \t]*(?:\{|//|/\*|$)",
    re.MULTILINE)
# A test of Catch2, doctest or GoogleTest, which all begin a line with a macro.
_CPP_TEST_RE = re.compile(
    r"^[ \t]*(?:TEST_CASE|SCENARIO|TEMPLATE_TEST_CASE|TEST|TEST_F|TEST_P|TYPED_TEST)[ \t]*\(",
    re.MULTILINE)
# Without a library a test is a program of its own. So is an app, so a `main`
# is a test only in a folder of tests.
_MAIN_RE = re.compile(r"^[ \t]*(?:int|auto)[ \t]+main[ \t]*\(", re.MULTILINE)
_TESTS_FOLDER_RE = re.compile(r"(?:^|/)[Tt]ests?/")

# Without a library the tests bring their own check, and one that only prints
# makes every test green: the first C++ project the pipeline wrote had that.
CTEST_RULES = """\
## C++ tests with CMake and CTest

- A test is a program that `add_test` registers. CTest reads its exit code and
  nothing else: 0 passes, anything else fails.
- A test must be able to fail. Where the project has no test library, the check
  it uses counts every false condition, and `main` returns 1 when that count is
  not 0. A check that only prints makes a broken program pass.
- A test library is used only when the repository already contains it: tests
  are built and run without a network.
"""


class CFamilyPack(LanguagePack):
    name = "c_family"
    frameworks = frozenset({"ctest"})
    also_tested_by = frozenset({"swift_test", "xcodebuild_test"})
    counts_tests = True

    def target_rules(self, test_strategy: dict) -> str:
        return CTEST_RULES if test_strategy.get("framework") == "ctest" else ""

    def count_tests(self, source: str, path: str = "") -> int:
        tests = len(_XCTEST_METHOD_RE.findall(source)) + len(_CPP_TEST_RE.findall(source))
        return tests or int(bool(_TESTS_FOLDER_RE.search(path) and _MAIN_RE.search(source)))
