"""The Python pack: pytest test counting, the seam-import design rule, and
the stand-in import pre-check."""
from __future__ import annotations

import re
from typing import Optional

from . import python_prechecks
from .base import RULE_SEAM_IMPORTS, LanguagePack


# `async def test_…` is a test too (pytest-asyncio, anyio); delivery's
# test_names already reads it (DEV-911).
_PYTEST_TEST_RE = re.compile(r'^\s*(?:async\s+)?def\s+test_\w+\s*\(')


def _count_pytest_tests(source: str) -> int:
    """Count pytest-style test functions in Python source."""
    count = 0
    in_multiline_string = False
    
    for line in source.splitlines():
        stripped = line.lstrip()
        
        # Skip comment lines entirely
        if stripped.startswith('#'):
            continue
        
        # Handle triple-quote state tracking
        if '"""' in line or "'''" in line:
            # Count occurrences of triple quotes on this line
            double_quotes = line.count('"""')
            single_quotes = line.count("'''")
            
            # If odd number of triple quotes, toggle state
            total_triple_quotes = double_quotes + single_quotes
            if total_triple_quotes % 2 == 1:
                in_multiline_string = not in_multiline_string
            
            # If we're now inside a multiline string, skip this line
            if in_multiline_string:
                continue
        
        # Skip if currently inside a multiline string
        if in_multiline_string:
            continue
        
        # Check for pytest test pattern
        if _PYTEST_TEST_RE.match(line):
            count += 1
    
    return count


# A file-scope `def`/`class`, or a file-scope assignment to one plain name
# (a constant, a compiled pattern, a table). Augmented assignment and
# attribute or subscript targets change an existing object and are statements.
_DECLARATION_HEADER_RE = re.compile(
    r"(?:(?:async[ \t]+)?(?P<kw>def|class)[ \t]+(?P<name>[A-Za-z_]\w*)"
    r"|(?P<target>[A-Za-z_]\w*)[ \t]*(?::[^=\n]+)?=(?!=))")


class PythonPack(LanguagePack):
    name = "python"
    frameworks = frozenset({"pytest"})
    # A Python seam must import the code under test (DEV-661); Swift has
    # module-level visibility and no import in a seam.
    design_rules = frozenset({RULE_SEAM_IMPORTS})
    # Resolver output. requirements.txt and pyproject.toml are NOT here: they
    # are hand-written and say what the code may import.
    generated_files = frozenset({
        "poetry.lock", "uv.lock", "Pipfile.lock", "pdm.lock",
    })

    counts_tests = True

    splits_declarations = True
    declaration_lead_prefixes = ("#", "@")

    def declaration_header(self, line: str) -> Optional[tuple[str, str]]:
        m = _DECLARATION_HEADER_RE.match(line)
        if m is None:
            return None
        if m.group("name"):
            return ("class" if m.group("kw") == "class" else "def",
                    m.group("name"))
        return "assignment", m.group("target")

    def count_tests(self, source: str, path: str = "") -> int:
        return _count_pytest_tests(source)

    def run_prechecks(self, files, context_files, test_strategy):
        return python_prechecks.run_python_prechecks(files, context_files)
