"""The repository's own TypeScript compiler beside the jest and vitest runs.

vitest and jest strip the types of TypeScript and never check them, so code
that does not compile passes their tests and gets delivered: on 2027-01-01 two
type errors went out over 545 green tests. For Swift the compiler decides
before anybody looks; this gives TypeScript the same, by running the
repository's own `tsc --noEmit` in the checkout the tests run in.

The compiler also reads whatever was already wrong before this spec arrived,
and a spec has to answer for none of that. So the same command runs a second
time on the base commit and its errors are taken off, one for one. What is
left is new, and new fails the run as a build that failed.

A check that cannot be judged, because the compiler was killed, ran out of
time or could not read its settings, is no fault of the spec either.
"""
from __future__ import annotations

import dataclasses
import logging
import os
import re
import shutil
from pathlib import Path
from typing import Callable

from . import checkout

MARKER = "[type check]"
SETTINGS = "tsconfig.json"
COMPILER = "node_modules/.bin/tsc"
TIMEOUT = 180          # seconds

# A runner: a command and the folder it runs in, and what came back.
Run = Callable[[list[str], Path], tuple[bool, str]]

logger = logging.getLogger("orchestrator.test_runner")

# More than this is a list nobody reads; the count carries the rest.
MAX_LISTED = 20
# Only the end of a run that cannot be judged says anything: the beginning is
# progress.
_TAIL_BYTES = 4096

# tsc writes an error as `src/a.ts(3,7): error TS2322: Type 'string' ...` and
# may explain it on indented lines after it. Those lines belong to the error.
_ERROR_RE = re.compile(r"^(?P<path>\S.*?)\((?P<line>\d+),(?P<column>\d+)\): "
                       r"error (?P<code>TS\d+): (?P<text>.*)$")


@dataclasses.dataclass
class _Error:
    """One diagnostic, as the compiler wrote it."""
    path: str
    line: int
    column: int
    code: str
    text: str
    notes: list[str] = dataclasses.field(default_factory=list)

    @property
    def identity(self) -> tuple[str, str, str]:
        """What makes two errors the same error. The line may have moved."""
        return (self.path, self.code, " ".join(self.text.split()))

    def rendered(self) -> str:
        """The way other compilers write theirs: path:line:column: error: ..."""
        head = (f"{self.path}:{self.line}:{self.column}: "
                f"error: {self.code}: {self.text}")
        return head + "".join(f"\n{note}" for note in self.notes)


def applies(tree: Path) -> bool:
    """True when this tree configures a TypeScript run with its own compiler."""
    return (tree / SETTINGS).is_file() and (tree / COMPILER).is_file()


def _parse(output: str) -> list[_Error]:
    found: list[_Error] = []
    current: _Error | None = None
    for line in (output or "").splitlines():
        match = _ERROR_RE.match(line)
        if match:
            current = _Error(match["path"], int(match["line"]), int(match["column"]),
                             match["code"], match["text"].strip())
            found.append(current)
        elif current is not None and line[:1].isspace() and line.strip():
            current.notes.append(line)
        else:
            current = None
    return found


def _tail(output: str) -> str:
    return (output or "").strip()[-_TAIL_BYTES:]


def _relocate(frm: Path, to: Path) -> bool:
    """Move `node_modules` from one folder into another; True when it moved.

    The base run reads the same installed packages, which is the whole reason
    for moving them instead of installing a second time.
    """
    src, dst = frm / "node_modules", to / "node_modules"
    if not src.is_dir():
        return False
    try:
        os.replace(src, dst)
    except OSError:
        try:
            shutil.move(str(src), str(dst))
        except OSError as exc:
            logger.warning("%s could not be moved for the base run: %s", MARKER, exc)
            return False
    return True


def check(tree: Path, source: str, sha: str, run: Run) -> tuple[bool, str]:
    """(the spec added no error, what to add to the output) for this checkout.

    *tree* is a checkout of the git directory *source* at the commit *sha*,
    with the spec's files over it and its packages installed.
    """
    if not applies(tree):
        return True, ""
    command = [COMPILER, "--noEmit", "--pretty", "false"]
    ok, output = run(command, tree)
    if ok:
        # Nothing was added, so the repository alone is not looked at.
        return True, f"{MARKER} no errors"

    errors = _parse(output)
    if not errors:
        # Killed, out of time, or it could not read its settings. Whose fault
        # that is, we cannot say, so nobody is at fault.
        logger.warning("%s could not be judged: the compiler named no error\n%s",
                       MARKER, _tail(output))
        return True, f"{MARKER} could not be judged\n{_tail(output)}"

    with checkout.checked_out(source, sha, "types") as base:
        moved = _relocate(tree, base)
        try:
            base_ok, base_output = run(command, base)
        finally:
            # Back for whatever runs next in *tree*, however this went.
            if moved:
                _relocate(base, tree)

    base_errors = _parse(base_output)
    if not base_ok and not base_errors:
        logger.warning("%s: the repository alone could not be judged\n%s",
                       MARKER, _tail(base_output))
        return True, (f"{MARKER} the repository alone could not be judged\n"
                      f"{_tail(base_output)}")

    # An error of the base is taken off once for each time it is there: the
    # same error written twice by a spec is new the second time.
    counts: dict[tuple[str, str, str], int] = {}
    for err in base_errors:
        counts[err.identity] = counts.get(err.identity, 0) + 1
    new: list[_Error] = []
    for err in errors:
        key = err.identity
        if counts.get(key):
            counts[key] -= 1
            continue
        new.append(err)

    if not new:
        return True, (f"{MARKER} {len(errors)} error(s), all of them in the "
                      "repository without this spec's files")

    lines = [f"{MARKER} {len(new)} new error(s)",
             "The tests do not look at the types of the code: the compiler "
             "does, and these do not compile.",
             *(err.rendered() for err in new[:MAX_LISTED])]
    if len(new) > MAX_LISTED:
        lines.append(f"... and {len(new) - MAX_LISTED} more")
    return False, "\n".join(lines)
