"""The tests a reviewer adds, and which of them are delivered (DEV-1233).

The reviewer is asked for the tests that are missing. They run before the
release gate, after the build check has recorded what it tested, so a delivery
that ships only that record leaves them behind. Here the run that included them
makes a record of its own: test files, in a run that passed as a whole, with the
bytes they had before and after it. Everything else stays behind, by name.
"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from coding_model_autonomous import Database, EventKind
from coding_model_autonomous.messages import TEST_PATH_RE
from coding_model_autonomous.workspace import ACTION_WRITTEN, read_bytes_nofollow, symlink_in_path

logger = logging.getLogger("orchestrator")

MODE = "reviewer_tests"
# A later one of these tested other files than the reviewer's were written for.
_NEW_ATTEMPT = ("pre_gate_build_check", "synthesis")


@dataclass
class Added:
    """The reviewer's tests of one run."""
    delivered: dict[str, str] = field(default_factory=dict)     # path -> sha256
    left_behind: dict[str, str] = field(default_factory=dict)   # path -> why

    def payload(self) -> dict:
        return {"role": "reviewer", "model_call": False, "mode": MODE,
                "hashes": self.delivered, "left_behind": self.left_behind}

    def leave(self, path: str, why: str) -> None:
        self.delivered.pop(path, None)
        self.left_behind[path] = why

    def markdown(self) -> str:
        """For the gate and the delivery report; empty when there are none."""
        said = ""
        if self.delivered:
            said += "\n\n**Tests the reviewer added, delivered with the code:**\n\n"
            said += "\n".join(f"- `{path}`" for path in self.delivered)
        if self.left_behind:
            said += "\n\n**Tests the reviewer added, left in the workspace:**\n\n"
            said += "\n".join(f"- `{path}`: {why}" for path, why in self.left_behind.items())
        return said


def _hash(spec_dir: Path, path: str) -> "str | None":
    """Of the file on disk, never through a link; None when there is none."""
    file = spec_dir / path
    try:
        if symlink_in_path(spec_dir, path) is not None or not file.is_file():
            return None
        return hashlib.sha256(read_bytes_nofollow(file)).hexdigest()
    except OSError:
        return None


def hashes(spec_dir: Path, outcomes: Iterable) -> "dict[str, str | None]":
    """What the reviewer wrote where it wanted to, before the tests run."""
    return {o.path: _hash(spec_dir, o.path) for o in outcomes if o.ok and o.action == ACTION_WRITTEN}


def judge(spec_dir: Path, before: "dict[str, str | None]", *, passed: bool) -> Added:
    """Which of the files hashed in *before* go along, after the run.

    *passed* is the whole run, the reviewer's tests included. The delivery
    leaves out one more kind: a path the repository has already.
    """
    added = Added()
    for path, had in before.items():
        if not TEST_PATH_RE.search(path):
            why = "it is no test file"
        elif not passed:
            why = "the run with it did not pass"
        elif had is None or _hash(spec_dir, path) != had:
            why = "it changed while the tests ran"
        else:
            added.delivered[path] = had
            continue
        added.left_behind[path] = why
    return added


def record(db: Database, spec, task, added: Added) -> None:
    """Keep it in the database: the workspace is writable by the tests."""
    if added.delivered or added.left_behind:
        db.record_event(EventKind.AGENT_RAN, spec_id=spec.id, task_id=task.id, payload=added.payload())


def _latest(db: Database, spec_id: str, kind: EventKind, key: str, values: tuple) -> "tuple[int, dict]":
    """(event id, payload) of the newest event whose *key* is one of *values*; (0, {}) without one."""
    for event in db.list_events_by_kind(spec_id=spec_id, kind=kind, limit=-1):
        try:
            payload = json.loads(event.payload_json or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get(key) in values:
            return event.id or 0, payload
    return 0, {}


def recorded(db: Database, spec_id: str) -> Added:
    """The record of the attempt that is being delivered, or an empty one."""
    made, payload = _latest(db, spec_id, EventKind.AGENT_RAN, "mode", (MODE,))
    attempt, _ = _latest(db, spec_id, EventKind.TEST_RAN, "phase", _NEW_ATTEMPT)
    if made < attempt:
        return Added()
    return Added(dict(payload.get("hashes") or {}), dict(payload.get("left_behind") or {}))
