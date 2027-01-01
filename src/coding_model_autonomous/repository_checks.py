"""The repository's own checks, run beside a spec's tests (DEV-1234).

A spec may name commands in its `test_strategy.checks`: a lint, a type check,
whatever the repository's gate already runs. They run in the checkout the
tests ran in, after the tests passed, and one the spec breaks sends the code
back to the model with the check's own output before the code gate opens, as a
build that failed does.

A check that fails in the checkout with the spec's files is tried a second
time in the same commit without them. One that fails there too is not the
spec's doing and does not count: the repository was already refusing that
code before this attempt arrived.

No shell reads a command. `shlex.split` is the only thing that turns the
declared text into anything executable, and what comes back is an argument
vector handed straight to the confined runner.
"""
from __future__ import annotations

import dataclasses
import logging
import shlex
import sys
from pathlib import Path
from typing import Callable, Optional

from . import checkout

MARKER = "[check]"
TIMEOUT = 300          # seconds, each

# A runner: a command and the folder it runs in, and what came back.
Run = Callable[[list[str], Path], tuple[bool, str]]

logger = logging.getLogger("orchestrator.test_runner")

_FAILED = f"{MARKER} failed: "
_NOT_COUNTED = (f"{MARKER} not counted: {{command}} fails in the repository "
                "without this spec's files too")
# What a model is shown of a check that failed is its end: a linter prints its
# progress and its summary, and the summary is the part with the files in it.
_TAIL = 4000


@dataclasses.dataclass
class _Result:
    """What one check reported: whether it passed, its output, and whether it
    still fails on the repository without the spec's files."""
    ok: bool
    output: str
    fails_on_base: bool = False


def problems(checks: object) -> list[str]:
    """What is wrong with a declared ``checks`` value, one text each.

    None and an empty list are fine: a spec with no checks is the ordinary
    case. Everything else that cannot be run is named here, at plan
    validation, where a round can fix it, rather than at the test phase where
    every attempt would fail the same way.
    """
    if checks is None:
        return []
    if not isinstance(checks, list):
        return [f"`checks` must be a list of commands, not one "
                f"{type(checks).__name__}"]
    if any(not isinstance(one, str) or not one.strip() for one in checks):
        return ["`checks` must be a list of commands, each a non-blank text; "
                "an empty or missing entry runs nothing and would pass"]
    found: list[str] = []
    for one in checks:
        try:
            shlex.split(one)
        except ValueError as exc:
            found.append(f"the check {one!r} cannot be read as a command: {exc}")
    return found


def _argv(command: str) -> list[str]:
    """The argument vector a declared command runs as.

    Only the first word is ever rewritten: `python` names whatever interpreter
    is running the pipeline, which is the one with the repository's packages in
    it. A later word that happens to read `python` is the command's own.
    """
    parts = shlex.split(command)
    if parts and parts[0] == "python":
        parts[0] = sys.executable
    return parts


def run_checks(tree: Path, source: str, sha: str, checks: list[str],
               run: Run) -> tuple[bool, str]:
    """(the spec broke no check, what to add to the output) for this checkout.

    *tree* is a checkout of the git directory *source* at the commit *sha*,
    with the spec's files over it and its packages installed. Every command
    runs, in its order; the repository without the spec's files is only looked
    at once something has failed there.
    """
    texts = [str(command) for command in checks]
    args = [_argv(text) for text in texts]
    # One entry per command, in order, then read back in order so the output is
    # the same whatever the checks did.
    results: list[_Result] = [_Result(ok, output)
                              for ok, output in (run(argv, tree) for argv in args)]

    failed = [index for index, one in enumerate(results) if not one.ok]
    if failed:
        # Only now: building a second checkout costs a git archive, and a green
        # run needs nothing from the repository alone.
        with checkout.base_beside(tree, source, sha, "checks") as base:
            for index in failed:
                still, _ = run(args[index], base)
                # It is the spec's failure only when the repository alone is
                # clean: one that fails there too was already refused.
                results[index].fails_on_base = not still

    lines: list[str] = []
    broken = False
    for index, text in enumerate(texts):
        result = results[index]
        if result.ok:
            lines.append(f"{MARKER} passed: {text}")
        elif result.fails_on_base:
            lines.append(_NOT_COUNTED.format(command=text))
        else:
            broken = True
            lines.append(f"{MARKER} failed: {text}")
            lines.append(str(result.output).strip()[-_TAIL:])
    return not broken, "\n".join(lines)


def _failed_start(text: str) -> int:
    """Where the first line a check wrote begins, or -1 when none did."""
    if text.startswith(_FAILED):
        return 0
    at = text.find("\n" + _FAILED)
    return -1 if at < 0 else at + 1


def feedback(output: str) -> Optional[str]:
    """What a retry is told when a check of the repository failed, else None.

    None whenever no check failed, so the caller keeps its own reading of the
    output: this is not a compile failure, and telling it in those words would
    send the retry after a compiler that said nothing.
    """
    start = _failed_start(output or "")
    if start < 0:
        return None
    return (
        "## A check of the repository failed\n\n"
        "The tests pass. The repository refuses code that fails its own "
        "checks, so nothing was reviewed yet.\n\n"
        "Fix what the check below reports in the files you wrote and change "
        "nothing else. Do not switch the check off, skip it, or change its "
        "configuration in the code.\n\n"
        f"```\n{output[start:]}\n```\n"
    )
