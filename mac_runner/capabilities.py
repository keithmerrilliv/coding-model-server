"""What this Mac runner can do, and how busy it is right now (DEV-998).

`/v1/version` used to answer "which commit are you serving?". With a second
runner on the fleet that question is not enough: the orchestrator has to pick a
runner per test run, and for that it needs to know which repositories that
runner has, which frameworks it can build, whether it takes device runs, which
Xcode it holds, and whether it is busy.

Standard library only — this module runs on the Mac and its tests run on Linux,
so nothing here may depend on the toolchain or on the network. Every probe is
best-effort: a runner that cannot answer says so with an empty string rather
than failing the endpoint, since a dispatch that is refused by a capability
probe is worse than one dispatched on a partial answer.
"""
from __future__ import annotations

import contextlib
import re
import subprocess
import threading
from typing import Iterable, Iterator

# `xcodebuild -version` reads a plist-free banner off the command line, so it
# is cheap — but a hung toolchain must not hold the endpoint open.
XCODE_TIMEOUT = 20

# The first line is `Xcode 27.3`; the second is the build, which nobody picks a
# runner by. Anything else means this is not the tool we asked about.
_XCODE_RE = re.compile(r"^Xcode\s+(\S+)$")

# The last version successfully read. A failure is deliberately NOT remembered:
# a toolchain that appears a minute later should be seen by the next caller,
# while a success is stable for the life of the process.
_XC_VERSION: "str | None" = None


class RunCounter:
    """How many test runs are in flight on this runner.

    FastAPI serves a plain `def` endpoint from a thread pool, so two dispatches
    really can be counted at once; the lock is what makes `count` a number
    rather than a torn read.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._value = 0

    @property
    def count(self) -> int:
        """Runs in flight right now. Read-only: only `running()` changes it."""
        with self._lock:
            return self._value

    @contextlib.contextmanager
    def running(self) -> "Iterator[None]":
        """Mark one run in flight for the duration of the `with` body.

        The decrement is in a `finally`, so a run that raises — an
        HTTPException out of the endpoint, most usefully — still leaves the
        count where it belongs instead of claiming a phantom run forever. The
        exception itself is not swallowed.
        """
        with self._lock:
            self._value += 1
        try:
            yield
        finally:
            with self._lock:
                self._value -= 1


# The one the server counts against, so `/v1/version` and `/v1/run_tests`
# agree about what "busy" means.
RUNS = RunCounter()


def xcode_version() -> str:
    """This Mac's Xcode version ("27.3"), or "" when it cannot be read.

    Cached once read, never cached on failure (see _XC_VERSION above).
    """
    global _XC_VERSION
    if _XC_VERSION is not None:
        return _XC_VERSION
    try:
        proc = subprocess.run(
            ["xcodebuild", "-version"],
            capture_output=True, text=True, timeout=XCODE_TIMEOUT, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        # Missing toolchain, or it hung. Not an error: /health stays answerable.
        return ""
    if proc.returncode != 0:
        return ""
    lines = (proc.stdout or "").strip().splitlines()
    if not lines:
        return ""
    match = _XCODE_RE.match(lines[0].strip())
    if match is None:
        return ""
    _XC_VERSION = match.group(1)
    return _XC_VERSION


def describe(repos: "Iterable[str]", frameworks: "Iterable[str]",
             device_tests: bool) -> "dict[str, object]":
    """The five facts the orchestrator chooses a runner by.

    Both name lists are sorted so two runners' answers compare directly, and
    `busy` is read at call time — a caller that wants it to mean something has
    to look while nothing is being dispatched.
    """
    return {
        "repos": sorted(repos),
        "frameworks": sorted(frameworks),
        "device_tests": bool(device_tests),
        "busy": RUNS.count,
        "xcode": xcode_version(),
    }
