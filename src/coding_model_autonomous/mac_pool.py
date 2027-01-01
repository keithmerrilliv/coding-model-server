"""Which Mac a request goes to (DEV-998).

runner_pool.py decides, from facts it is given. This module gets the facts: it
asks every Mac runner what it can do, counts what this process has sent and not
got back yet, and remembers which Mac a spec was last tested on, so that its
attempts stay comparable.
"""
from __future__ import annotations

import logging
import os
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from typing import Callable, Iterator, Mapping, Optional

import requests
from urllib3.exceptions import NewConnectionError

from .runner_pool import Capabilities, Choice, Runner, choose, load_pool, read_capabilities, xcode_mismatch

logger = logging.getLogger("orchestrator.test_runner")

States = Mapping[str, Optional[Capabilities]]

_LOCK = threading.Lock()
_SENT: Counter[str] = Counter()       # runner -> runs this process waits for
_LAST: dict[str, str] = {}            # spec -> the runner of its last run


def pool(single: Runner) -> list[Runner]:
    """The runners of `MAC_RUNNERS`, or *single*, the one of the two old settings."""
    return load_pool(os.environ) if os.getenv("MAC_RUNNERS", "").strip() else [single]


def ask(runners: list[Runner], version: Callable[[Runner], Optional[dict]]) -> dict[str, Optional[Capabilities]]:
    """What each runner says about itself, None for one that does not answer.

    All at once: one that is gone must not cost the others its time limit."""
    with ThreadPoolExecutor(max_workers=len(runners)) as threads:
        states = dict(zip((r.name for r in runners),
                          map(read_capabilities, threads.map(version, runners))))
    if note := xcode_mismatch(states):
        logger.warning("%s: a verdict on one says less about the other", note)
    return states


@contextmanager
def reserved(runners: list[Runner], states: States, *, repo: str, framework: Optional[str],
             on_device: bool = False, spec: Optional[str] = None) -> Iterator[Choice]:
    """The choice for one run, counted as sent while the block lasts.

    Two specs that ask at the same moment are both told that every Mac is
    free, so what was just sent counts as well. Without a *framework* (a read
    of files) any will do.
    """
    with _LOCK:
        seen = {name: caps and replace(
            caps, busy=caps.busy + _SENT[name],
            frameworks=caps.frameworks if framework else None) for name, caps in states.items()}
        choice = choose(runners, seen, repo=repo, framework=framework or "", on_device=on_device,
                        prefer=_LAST.get(spec or ""))
        if choice.runner:
            _SENT[choice.runner.name] += 1
    try:
        yield choice
    finally:
        if choice.runner:
            with _LOCK:
                _SENT[choice.runner.name] -= 1


def remember(spec: str, runner: Runner) -> None:
    """*spec* was tested on *runner*, and goes back there while it can."""
    _LAST[spec] = runner.name


def never_arrived(error: Exception) -> bool:
    """The request did not reach the runner, so another one may take it.

    A connection that broke later says nothing: that Mac may be at work on it.
    """
    if isinstance(error, requests.ConnectTimeout):
        return True
    cause = error.args[0] if isinstance(error, requests.ConnectionError) and error.args else None
    return isinstance(getattr(cause, "reason", cause), NewConnectionError)


def said(choice: Choice) -> str:
    """Why no runner was chosen, each by name."""
    return f"{choice.reason} ({'; '.join(f'{name}: {why}' for name, why in choice.skipped)})"
