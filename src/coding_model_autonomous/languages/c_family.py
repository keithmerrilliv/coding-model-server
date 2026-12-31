"""The C-family pack: C, C++, Objective-C and Objective-C++.

Detection, and counting Objective-C tests. It opts into no design rule: a
header holds many types and is named for none of them in particular (LLab's
`LSystem.h` declares `NodeType`, `Texture`, `Node` and `LSystem`), so the
one-type-per-file completeness rule would ask for files the design must not
have (DEV-831).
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


class CFamilyPack(LanguagePack):
    name = "c_family"
    also_tested_by = frozenset({"swift_test", "xcodebuild_test"})
    counts_tests = True

    def count_tests(self, source: str) -> int:
        return len(_XCTEST_METHOD_RE.findall(source))
