"""C++ projects built with CMake and tested with CTest (DEV-1254).

One confined command configures, builds and tests a CMake project, and this
module reads what came of it. It builds twice, as Debug and as Release: what
is delivered is optimised, and an optimising compiler warns of more and brings
out faults that stay hidden without it. Debug comes first, because its errors
and its `assert`s say more. Only the compiler writes errors as
``path:line:column: error: text``, which is the shape the rest of the pipeline
reads; cmake spreads an error over several lines, the linker gives a line and no
column, and a missing header is a ``fatal error:``, so each of those is put into
that shape here rather than passed through.

It imports the standard library only.
"""
from __future__ import annotations

import dataclasses
import re
from pathlib import Path
from typing import Callable, Optional

MARKER = "[ctest]"
NOT_CONFIGURED = f"{MARKER} the project could not be configured"
NOT_BUILT = f"{MARKER} the project does not build"
NOT_BUILT_OPTIMISED = f"{MARKER} the project builds, but not with optimisation (Release)"
TESTS_OPTIMISED = f"{MARKER} the tests, built with optimisation (Release)"
NO_TESTS = f"{MARKER} no test ran: the project registers each test program with add_test"
FAILED_TESTS = "[failed tests]"
SECONDS_PER_TEST = 60
MAX_ERRORS = 20
MAX_PER_TEST = 2000
MAX_CHARS = 6000

Confined = Callable[[list[str], Path, int], tuple[bool, str]]

# Both builds come before any test: a run that stops at a build then holds no
# summary of passed tests that could be read as its result.
COMMAND: list[str] = [
    "sh", "-c",
    f"""exec 2>&1
build=$(mktemp -d) || exit 1
trap 'rm -rf "$build"' EXIT
make_it() {{
  cmake -S . -B "$build/$1" -G "Unix Makefiles" -DCMAKE_BUILD_TYPE=$1 || {{ echo "{NOT_CONFIGURED}"; exit 1; }}
  cmake --build "$build/$1" --parallel 8 -- --output-sync=target --keep-going || {{ echo "$2"; exit 1; }}
}}
test_it() {{
  ctest --test-dir "$build/$1" --output-on-failure --no-tests=error --timeout {SECONDS_PER_TEST}
}}
make_it Debug "{NOT_BUILT}"
make_it Release "{NOT_BUILT_OPTIMISED}"
test_it Debug || exit 1
echo "{TESTS_OPTIMISED}"
test_it Release""",
]


@dataclasses.dataclass(frozen=True)
class Counts:
    passed: int
    failed: int


_SUMMARY_RE = re.compile(
    r"^(?P<percent>\d+)% tests? passed, (?P<failed>\d+) tests? failed out of (?P<total>\d+)$")


def counts(output: str) -> Optional[Counts]:
    """What ctest's summary line says ran and failed, or None when it says nothing."""
    found = None
    for line in (output or "").splitlines():
        m = _SUMMARY_RE.match(line.strip())
        if m:
            found = m
    if found is None or int(found.group("total")) == 0:
        return None
    total = int(found.group("total"))
    failed = int(found.group("failed"))
    return Counts(passed=total - failed, failed=failed)


def run(root: Path, timeout: int, confined: Confined) -> tuple[bool, str]:
    """Build and test the CMake project in *root*, with the caller's confinement."""
    exited, output = confined(COMMAND, root, timeout)
    if exited and counts(output) is not None:
        return True, output
    said = explain(output)
    if not said:
        return False, output
    return False, f"{output.rstrip()}\n\n{said}"


_NO_TESTS_LINE = "No tests were found!!!"

_COMPILER_RE = re.compile(
    r"^(?P<path>\S+?):(?P<line>\d+):(?P<col>\d+):\s*(?:fatal\s+)?error:\s*(?P<msg>\S.*)$")
_LINKER_KEYWORDS = ("undefined reference to", "multiple definition of")
_LINKER_RE = re.compile(
    r"(" + "|".join(re.escape(k) for k in _LINKER_KEYWORDS) + r") `(?P<sym>[^']*)'")
_SECTION_RE = re.compile(r"\([^()]*\):\s*$")
_PLACE_RE = re.compile(r"(?P<path>[^\s:]+):(?P<line>\d+):$")

_CMAKE_AT_RE = re.compile(
    r"^CMake Error at (?P<path>\S+):(?P<line>\d+)\s*(?:\([^()]*\)\s*)?:\s*(?P<text>.*)$")
_CMAKE_BARE_RE = re.compile(r"^CMake Error:\s*(?P<text>.*)$")

# ctest pads the numbers once there are ten tests: " 1/10 Test  #1: adds".
_RESULT_RE = re.compile(
    r"^ *\d+/\d+ Test +#\d+: (?P<name>.*?)(?P<rest>\*+.*| {3}Passed.*)$")
_START_RE = re.compile(r"^\s+Start +\d+:")
_DURATION_RE = re.compile(r"\s+\d+(?:\.\d+)? sec$")


def _one_space(text: str) -> str:
    return " ".join(text.split())


def _cmake_errors(lines: list[str]) -> list[str]:
    """cmake's errors as placed one-line diagnostics."""
    found: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        at = _CMAKE_AT_RE.match(line)
        bare = None if at else _CMAKE_BARE_RE.match(line)
        i += 1
        if at is None and bare is None:
            continue
        pieces: list[str] = []
        if at is not None:
            pieces.append(at.group("text").strip())
            while i < len(lines) and (not lines[i].strip() or lines[i][:1].isspace()):
                pieces.append(lines[i].strip())
                i += 1
        elif bare is not None:
            pieces.append(bare.group("text").strip())
        said = _one_space(" ".join(p for p in pieces if p))
        if at is not None:
            found.append(f"{at.group('path')}:{at.group('line')}:1: error: {said}")
        else:
            found.append(f"error: {said}")
    return [l for l in found if l.split(": error: ", 1)[-1].strip()]


def _compiler_and_linker_errors(lines: list[str]) -> list[str]:
    """The compiler's errors as they stand, and the linker's placed."""
    found: list[str] = []
    for line in lines:
        m = _COMPILER_RE.match(line)
        if m:
            found.append(f"{m.group('path')}:{m.group('line')}:{m.group('col')}: "
                         f"error: {m.group('msg')}")
            continue
        link = _LINKER_RE.search(line)
        if link is None:
            continue
        prefix = line[:link.start()].split(";", 1)[0].rstrip()
        prefix = _SECTION_RE.sub("", prefix).rstrip()
        place = _PLACE_RE.search(prefix)
        said = f"{link.group(1)} '{link.group('sym')}'"
        if place is not None:
            found.append(f"{place.group('path')}:{place.group('line')}:1: error: {said}")
        else:
            found.append(f"error: {said}")
    return found


def _listed(errors: list[str], head: str) -> str:
    """Distinct errors, at most MAX_ERRORS of them, then how many were left out."""
    seen: list[str] = []
    for line in errors:
        if line not in seen:
            seen.append(line)
    if not seen:
        return ""
    shown = seen[:MAX_ERRORS]
    lines_out = [f"{head}:"] + shown
    if len(seen) > len(shown):
        lines_out.append(f"({len(seen) - len(shown)} more)")
    return "\n".join(lines_out)


def _failed_tests(output: str) -> str:
    """Each test that did not pass: how it ended and what it printed."""
    lines = (output or "").splitlines()
    counted = counts(output)
    failures: list[tuple[str, str, list[str]]] = []
    i = 0
    while i < len(lines):
        m = _RESULT_RE.match(lines[i])
        i += 1
        if m is None or not m.group("rest").startswith("*"):
            continue
        said = _DURATION_RE.sub("", m.group("rest").lstrip("*").strip())
        printed: list[str] = []
        while i < len(lines) and not _START_RE.match(lines[i]) \
                and not _SUMMARY_RE.match(lines[i].strip()):
            printed.append(lines[i])
            i += 1
        name = re.sub(r"\s*\.{3,}\s*$", "", m.group("name")).rstrip()
        failures.append((name, said, printed))
    if not failures:
        return ""

    total = counted.failed + counted.passed if counted is not None else 0
    head = f"{FAILED_TESTS} {len(failures)} of {total}" if total else f"{FAILED_TESTS} {len(failures)}"
    if TESTS_OPTIMISED in lines:
        # The Release tests run only once the Debug ones have passed.
        head += ", only when built with optimisation (Release)"

    result_lines: list[str] = [head]
    shown_len = len(head) + 1
    left = 0

    for idx, (name, said, printed) in enumerate(failures):
        body = "\n".join(printed).strip("\n")
        if len(body) > MAX_PER_TEST:
            body = body[:MAX_PER_TEST] + " ..."
        entry_lines = [f"- {name}: {said}"]
        if body:
            for line in body.split("\n"):
                entry_lines.append(f"  {line}" if line else "")
        entry_text = "\n".join(entry_lines)
        entry_cost = len(entry_text) + 1
        if result_lines and shown_len + entry_cost > MAX_CHARS:
            left = len(failures) - idx
            break
        result_lines.extend(entry_lines)
        shown_len += entry_cost

    if left:
        result_lines.append(f"({left} more)")
    return "\n".join(result_lines)


def explain(output: str) -> str:
    """What *output* says about why a run was red, or "" when it says nothing."""
    lines = (output or "").splitlines()
    whole = {line.strip() for line in lines}
    if NOT_CONFIGURED in whole:
        return _listed(_cmake_errors(lines), NOT_CONFIGURED)
    for said in (NOT_BUILT, NOT_BUILT_OPTIMISED):
        if said in whole:
            return _listed(_compiler_and_linker_errors(lines), said)
    if _NO_TESTS_LINE in whole:
        return NO_TESTS
    return _failed_tests(output)
