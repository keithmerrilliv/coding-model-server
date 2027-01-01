"""Why a test failed, read from Xcode's own test report (DEV-1239).

`xcodebuild` prints the name of a failed test and not what it expected. The
file, the line, the values and the comment live only in Xcode's test report,
which is deleted with the run, so a model sent back had to guess. This reads
that report and says, for every failure, which test it was, where, and what it
expected.

It is connected to the runner later, by hand; nothing here changes a run.
"""
from __future__ import annotations

import json
import logging
import subprocess
from typing import Callable

# Relative on purpose: the command that reads it runs inside the worktree,
# which is thrown away afterwards, so nothing is left behind to clean up.
BUNDLE = ".runner-report.xcresult"
READ_CMD = ["xcrun", "xcresulttool", "get", "test-results", "tests",
            "--path", BUNDLE]
READ_TIMEOUT = 60
MARKER = "[failed tests]"
MAX_PER_MESSAGE = 800
MAX_CHARS = 5000

logger = logging.getLogger("mac-runner")


def _text(node: dict[str, object], key: str) -> str:
    """The string *key* holds, or "" when it is absent or of another shape."""
    value = node.get(key)
    return value if isinstance(value, str) else ""


def _place(node: dict[str, object], root: str) -> str:
    """`path:line` for a failure message, or "" when the place is unknown.

    The report gives the path the way the build machine saw it, which is the
    worktree itself or the same folder under /private, so both are cut back to
    a path the reader can open. A path from anywhere else stays as it is.
    """
    source = node.get("sourceLocation")
    if not isinstance(source, dict):
        return ""
    path = source.get("filePath")
    if not isinstance(path, str) or not path:
        return ""
    for prefix in (f"/private{root}/", f"{root}/"):
        if root and path.startswith(prefix):
            path = path[len(prefix):]
            break
    line = source.get("lineNumber")
    if isinstance(line, int) and not isinstance(line, bool):
        return f"{path}:{line}"
    return path


def _block(case: str, arguments: str, node: dict[str, object], root: str) -> str:
    """One failure as lines: a header naming the test, then its message."""
    head = "- " + (case or _text(node, "name"))
    if arguments:
        head += f" with {arguments}"
    place = _place(node, root)
    if place:
        head += f", {place}"
    text = _text(node, "name").strip()
    if len(text) > MAX_PER_MESSAGE:
        text = text[:MAX_PER_MESSAGE] + " ..."
    body = "\n".join("  " + line for line in text.splitlines())
    return f"{head}\n{body}" if body else head


def _collect(nodes: object, case: str, arguments: str, blocks: list[str],
             root: str) -> None:
    """Append one block per failure message, in the order of the report.

    A plan holds bundles, they hold suites, they hold test cases, and a case
    may hold one Arguments node per set of arguments it ran with. So the walk
    goes to any depth, and only messages below a test case are collected: the
    case they belong to is what makes a message actionable.
    """
    if not isinstance(nodes, list):
        return
    for node in nodes:
        if not isinstance(node, dict):
            continue
        kind = _text(node, "nodeType")
        # Names of their own: what this node says holds below it, not for the
        # nodes beside it.
        below_case, below_arguments = case, arguments
        if kind == "Test Case":
            if _text(node, "result") == "Passed":
                continue
            below_case, below_arguments = _text(node, "nodeIdentifier") or _text(node, "name"), ""
        elif kind == "Arguments":
            below_arguments = _text(node, "name")
        elif kind == "Failure Message":
            blocks.append(_block(case, arguments, node, root))
        _collect(node.get("children"), below_case, below_arguments, blocks, root)


def reasons(report: str, root: str) -> str:
    """What each failed test expected, from the JSON *report* prints.

    *root* is the folder the tests were built in. Raises ValueError when *report*
    is not such a report, which is how `why` tells a bad report from a run with
    nothing wrong in it.
    """
    try:
        parsed = json.loads(report)
    except ValueError as exc:
        raise ValueError("the text is not JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError("the report is not an object")
    nodes = parsed.get("testNodes", [])
    if not isinstance(nodes, list):
        raise ValueError("the report holds no test nodes")
    blocks: list[str] = []
    _collect(nodes, "", "", blocks, root)
    if not blocks:
        return ""
    lines = [f"{MARKER} what each expected, from Xcode's report"]
    total = len(lines[0])
    dropped = 0
    for index, block in enumerate(blocks):
        # The first block is never left out: it is the nearest thing to a
        # reason, and a report that starts with one huge failure still owes
        # the reader the first line of it.
        if index and total + len(block) + 1 > MAX_CHARS:
            dropped = len(blocks) - index
            break
        lines.append(block)
        total += len(block) + 1
    if dropped:
        lines.append(f"({dropped} more)")
    return "\n".join(lines)


def why(run: Callable[[list[str]], subprocess.CompletedProcess[str]],
        root: str) -> str:
    """Read the report with *run* and return `reasons` of what it printed.

    "" whenever there is nothing to say or the report cannot be read: the
    verdict of the tests is already there, so a missing bundle, a tool that is
    not installed or a report that is not JSON costs nothing but a warning.
    """
    try:
        done = run(READ_CMD)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("could not read Xcode's test report: %s", exc)
        return ""
    if done.returncode != 0:
        logger.warning("reading Xcode's test report exited %s: %s",
                       done.returncode, (done.stderr or "").strip())
        return ""
    try:
        return reasons(done.stdout or "", root)
    except ValueError as exc:
        logger.warning("Xcode's test report could not be read: %s", exc)
        return ""
