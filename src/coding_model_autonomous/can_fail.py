"""Whether a spec's tests can fail: its code is broken on purpose, and the tests
run again (DEV-1256).

One mistake at a time goes into the checkout the tests have just passed in, and
only the tests that are about the changed code run. What comes back is a count,
which no model has a say in. When the tests notice fewer than a third, they
cannot fail as they should, and the attempt goes back. The mistakes nobody
noticed are listed for whoever writes the missing tests.

Where the line lies was measured on 63 delivered specs: their tests noticed 87%
of the mistakes, and the weakest of them half. The one attempt known to have a
check that never counted noticed 2 of 12, and those only because the program
crashed. So "noticed none" would have let it pass.

The checkout is thrown away afterwards, and model-written code has run in it. So
a file is written only where a regular file of the checkout lies, never through
a link.
"""
from __future__ import annotations

import dataclasses
import difflib
import os
import re
import time
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

from .mistakes import Mistake, mistakes

MARKER = "[mistakes]"
FAILED = f"{MARKER} failed: "
SECONDS = 60.0          # in all, and the run in hand is finished
MOST = 12
# With fewer usable mistakes than this, a small share proves nothing.
ENOUGH = 4
FEWEST = 1 / 3
MAX_LISTED = 8

# Runs the tests: True when they passed, False when not, None when they could not
# run, as when the mistake does not compile.
Run = Callable[[], Optional[bool]]


@dataclasses.dataclass
class Result:
    noticed: int = 0
    missed: list[Mistake] = dataclasses.field(default_factory=list)
    unusable: int = 0
    left: int = 0       # not tried, for want of time

    @property
    def tried(self) -> int:
        return self.noticed + len(self.missed)


def choose(files: Mapping[str, tuple[str, Optional[str]]], most: int = MOST) -> list[Mistake]:
    """At most *most* mistakes over all *files*, in an order that is spread over
    them from the start, so that a run cut short has still seen every part.

    *files* is path -> (the text now, the text before, None for a new file). Only
    changed lines get a mistake.
    """
    found = [mistake for path, (now, before) in files.items()
             for mistake in mistakes(path, now, changed_lines(now, before), most=len(now) + 1)]
    if len(found) > most:
        found = [found[i * len(found) // most] for i in range(most)]
    width = max(1, (len(found) - 1).bit_length())
    return [found[i] for i in sorted(range(len(found)), key=lambda i: f"{i:0{width}b}"[::-1])]


def changed_lines(now: str, before: Optional[str]) -> Optional[set[int]]:
    """The lines of *now*, from 1, that *before* does not have. None for all of them."""
    if before is None:
        return None
    matcher = difflib.SequenceMatcher(None, before.split("\n"), now.split("\n"), autojunk=False)
    return {line + 1 for tag, _, _, start, end in matcher.get_opcodes()
            if tag != "equal" for line in range(start, end)}


def try_out(tree: Path, chosen: Sequence[Mistake], run: Run, seconds: float = SECONDS,
            clock: Callable[[], float] = time.monotonic) -> Result:
    """Put each mistake into *tree*, run the tests, and put the file back."""
    result, end = Result(), clock() + seconds
    for done, mistake in enumerate(chosen):
        if clock() >= end:
            result.left = len(chosen) - done
            break
        where = tree / mistake.path
        if not _is_own_file(tree, where):
            result.unusable += 1
            continue
        as_it_was = where.read_bytes()
        try:
            _overwrite(where, mistake.source.encode())
            passed = run()
        finally:
            _overwrite(where, as_it_was)
        if passed is None:
            result.unusable += 1
        elif passed:
            result.missed.append(mistake)
        else:
            result.noticed += 1
    return result


def report(result: Result) -> str:
    """What a reader of the test output has to know, or "" when nothing was tried."""
    if not result.tried:
        return ""
    if result.tried >= ENOUGH and result.noticed < FEWEST * result.tried:
        lines = [f"{FAILED}the tests noticed only {result.noticed} of {result.tried} deliberate mistakes in "
                 "the new code, made one at a time. So that they pass says little. Look first at how a "
                 "failed check reaches the result of the run, and then at what no test looks at."]
    else:
        lines = [f"{MARKER} {result.noticed} of {result.tried} deliberate mistakes in the new code were "
                 "noticed by the tests"]
    lines += [f"{MARKER} not noticed: {m.path}:{m.line}: `{m.before}` -> `{m.after}`"
              for m in sorted(result.missed, key=lambda m: (m.path, m.line))[:MAX_LISTED]]
    if len(result.missed) > MAX_LISTED:
        lines.append(f"{MARKER} ({len(result.missed) - MAX_LISTED} more not noticed)")
    return "\n".join(lines)


_COUNT_RE = re.compile(rf"^{re.escape(MARKER)} (\d+ of \d+ deliberate mistakes .*)$", re.MULTILINE)
_MISSED_RE = re.compile(rf"^{re.escape(MARKER)} not noticed: (.+)$", re.MULTILINE)


def count_line(output: str) -> str:
    """The count as a sentence, from a run's output; "" when none was made."""
    found = _COUNT_RE.findall(output or "")
    return found[-1] if found else ""


def not_noticed(output: str) -> list[str]:
    """The listed mistakes, as `path:line: before -> after`, from a run's output."""
    return _MISSED_RE.findall(output or "")


def _is_own_file(tree: Path, where: Path) -> bool:
    return where.is_file() and not where.is_symlink() and where.resolve().is_relative_to(tree.resolve())


def _overwrite(where: Path, content: bytes) -> None:
    with os.fdopen(os.open(where, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW), "wb") as file:
        file.write(content)
