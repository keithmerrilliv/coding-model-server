"""Breaks a green attempt's code on purpose and says what its tests noticed (DEV-1256).

can_fail.py and mistakes.py decide which mistakes and what the count means.
This finds the attempt's code and tests, makes a checkout for it, and knows how
each test framework runs a few test files quickly.

The checkout is a fresh one and not the one the tests ran in: what ran there
may have changed it. Only the attempt's own tests run, because the count is
about them. An attempt that brings none is not judged.

It never raises. The tests passed already, and a fault in here is no fault of
the attempt.
"""
from __future__ import annotations

import logging
import re
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Collection, Iterator, Optional

from . import can_fail, checkout

logger = logging.getLogger("orchestrator.test_runner")

# (command, folder, seconds, extra environment) -> (exited with 0, output)
Confined = Callable[[list[str], Path, int, dict[str, str]], tuple[bool, str]]

WEAK_SPEC = f"{can_fail.MARKER} the tests the spec gives are weak: "

_TEST_RE = re.compile(
    r"(?:^|/)[Tt]ests?/|(?:^|/)(?:test_[^/]+|[^/]+_test)\.py$|\.(?:test|spec)\.[cm]?[jt]sx?$"
    r"|_test\.(?:cc|cpp|cxx)$")
# A mistake can make a loop that never ends. That is noticed, and soon.
_LEAST_SECONDS = 10
_TIMES_THE_CLEAN_RUN = 5

# The build folder stays in the checkout, so that each mistake compiles one file
# and not the project. 77 says that the project did not build.
_CTEST = """exec 2>&1
cmake -S . -B .mistakes -G "Unix Makefiles" -DCMAKE_BUILD_TYPE=Debug >/dev/null || exit 77
cmake --build .mistakes --parallel 8 || { echo "[mistakes] did not build"; exit 77; }
ctest --test-dir .mistakes --stop-on-failure --no-tests=error --timeout 10"""


def measure(spec_dir: Path, framework: str, source: Optional[str], ref: Optional[str], confined: Confined,
            provision: Callable[[Path], tuple[bool, str]], seconds: float,
            protected_paths=None, given: Collection[str] = ()) -> str:
    """The report of can_fail.py for the attempt in *spec_dir*, or "" when there is nothing to say.

    *source* and *ref* are the repository and the commit its tests ran on, None
    for a project without one. *given* are the files the spec brought finished:
    when all the tests are among them, nobody the attempt goes back to could
    mend them, so a low count is said and does not fail.
    """
    if seconds <= 0:
        return ""
    try:
        with _checkout(spec_dir, source, ref, protected_paths) as made:
            if made is None or made.tree is None:
                return ""
            tests = [f for f in made.written.files if _TEST_RE.search(f)]
            said = _measure(made.tree, [f for f in made.written.files if f not in tests], tests,
                            framework, source, made.sha, confined, provision, seconds)
        if said.startswith(can_fail.FAILED) and set(tests) <= set(given):
            said = WEAK_SPEC + said[len(can_fail.FAILED):]
        return said
    except Exception as exc:
        logger.warning("the attempt in %s could not be tried with deliberate mistakes: %s: %s",
                       spec_dir.name, type(exc).__name__, exc)
        return ""


@contextmanager
def _checkout(spec_dir: Path, source: Optional[str], ref: Optional[str],
              protected_paths) -> Iterator[Optional[checkout.ForSpec]]:
    if source is not None:
        with checkout.for_spec(spec_dir, "", source, ref, protected_paths) as made:
            yield made
        return
    with tempfile.TemporaryDirectory(prefix="mistakes-", ignore_cleanup_errors=True) as tmp:
        tree = Path(tmp).resolve() / "project"
        tree.mkdir()
        yield checkout.ForSpec("", tree=tree, written=checkout.write_over(spec_dir, tree, protected_paths))


def _measure(tree: Path, code: list[str], tests: list[str], framework: str, source: Optional[str], sha: str,
             confined: Confined, provision: Callable[[Path], tuple[bool, str]], seconds: float) -> str:
    command = _command(framework, tests)
    chosen = can_fail.choose({path: texts for path in code if (texts := _texts(tree, path, source, sha))})
    if command is None or not chosen:
        return ""
    if framework in ("jest", "vitest"):
        ok, _ = provision(tree)
        if not ok:
            return ""
    env = checkout.environment(tree) if framework in ("pytest", "python") else {}
    began = time.monotonic()
    ok, _ = confined(command, tree, 120, env)
    clean = time.monotonic() - began
    if not ok:      # they pass with the whole suite and not alone: nothing could be told apart
        return ""
    limit = int(max(_LEAST_SECONDS, _TIMES_THE_CLEAN_RUN * clean))

    def run() -> Optional[bool]:
        passed, output = confined(command, tree, limit, env)
        return None if not passed and "[mistakes] did not build" in output else passed

    result = can_fail.try_out(tree, chosen, run, seconds)
    logger.info("deliberate mistakes: %d of %d noticed, %d unusable, %d not tried, %.0f s",
                result.noticed, result.tried, result.unusable, result.left, time.monotonic() - began)
    return can_fail.report(result)


def _texts(tree: Path, path: str, source: Optional[str], sha: str) -> Optional[tuple[str, Optional[str]]]:
    """The file now, and in the repository; None when it is no text."""
    try:
        now = (tree / path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if source is None:
        return now, None
    before = subprocess.run(["git", "--git-dir", source, "show", "--end-of-options", f"{sha}:{path}"],
                            capture_output=True, timeout=30)
    return now, before.stdout.decode("utf-8", "replace") if before.returncode == 0 else None


def _command(framework: str, tests: list[str]) -> Optional[list[str]]:
    """Runs *tests* and stops at the first that fails; None when that cannot be done."""
    if framework == "ctest":
        return ["sh", "-c", _CTEST]
    if not tests:
        return None
    if framework in ("pytest", "python"):
        return [sys.executable, "-m", "pytest", "-x", "-q", "--tb=no", "-p", "no:cacheprovider",
                *[t for t in tests if checkout.TEST_FILE_RE.search(t)]]
    if framework == "vitest":
        return ["node_modules/.bin/vitest", "run", "--bail", "1", *tests]
    if framework == "jest":
        return ["node_modules/.bin/jest", "--ci", "--bail", *tests]
    if framework == "node_test":
        return ["node", "--test", *tests]
    return None


# ── what is made of it ──────────────────────────────────────────────────────


_SHARE_RE = re.compile(rf"^{re.escape(can_fail.MARKER)} .*?(\d+) of (\d+) deliberate mistakes", re.MULTILINE)


def share(output: str) -> Optional[tuple[int, int]]:
    """(noticed, tried) from a run's output, whatever was made of it."""
    found = _SHARE_RE.findall(output or "")
    return (int(found[-1][0]), int(found[-1][1])) if found else None


def failure(output: str) -> Optional[str]:
    """The line that fails an attempt, when its tests noticed too little."""
    return next((line for line in (output or "").splitlines() if line.startswith(can_fail.FAILED)), None)


def feedback(output: str) -> Optional[str]:
    """What the next attempt is told when its tests noticed too little, else None."""
    line = failure(output)
    if line is None:
        return None
    listed = "\n".join(f"- {mistake}" for mistake in can_fail.not_noticed(output))
    return (
        "## The tests cannot fail as they should\n\n"
        "The tests pass. They went on passing when the code was broken on purpose, so nothing was "
        f"reviewed yet: {line[len(can_fail.FAILED):]}\n\n"
        "These mistakes were put into the code one at a time, and every test still passed:\n\n"
        f"{listed}\n\n"
        "Mend the tests, and change the code only where a mended test shows a fault in it. A test that "
        "checks something must end in a failed run when the check is false. Then look at which behaviour "
        "no test checks.\n")


def gate_lines(output: str) -> str:
    """For the person at the code gate: the count, and what went unnoticed."""
    weak = next((line for line in (output or "").splitlines() if line.startswith(WEAK_SPEC)), None)
    count = weak[len(can_fail.MARKER) + 1:] if weak else can_fail.count_line(output)
    if not count:
        return ""
    missed = "".join(f"  - {mistake}\n" for mistake in can_fail.not_noticed(output))
    return f"Deliberate mistakes: **{count}**.\n" + (f"Not noticed:\n{missed}" if missed else "")
