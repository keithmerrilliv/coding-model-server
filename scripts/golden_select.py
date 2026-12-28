#!/usr/bin/env python3
"""DEV-978: find the archived implementer attempts the golden set can draw on.

    venv/bin/python scripts/golden_select.py [--json OUT]

Reads the task database and the archived spec workspaces, read-only, and
lists three kinds of replayable implementer attempt:

* **near misses**: the attempt that followed a code-review rejection "The
  code does not compile" whose build output shows one or two compiler errors,
  deduplicated by file, line and message, all in one file (the 2026-12-04
  measurement's definition). The case replays the *next* attempt, with the
  rejection note served back, and passes when the pipeline's pre-gate build
  check passes.
* **done-spec first attempts**: retry 0 of a spec that reached DONE, replayed
  from its approved design.
* **retries**: every later attempt that is not a near miss, whatever sent it
  back (edits that did not apply, a red test, a reviewer, a build), which is
  where the harder cases are (DEV-1048). ``spec_status`` says how the spec
  ended. Only a DONE spec has a delivered answer to show the case can be
  solved; for the others, freeze one only after a replay has passed it.

A candidate is kept only when its state can be rebuilt: the rejected
attempt's snapshot (``retry_history/retry_<r>``) exists, and a Swift case
has the commit the runner served recorded in that snapshot's context. Pytest
rejections whose error is the sandbox failing to import the repository's own
package (DEV-626, a pipeline fault, not the model's) are excluded with that
reason, as is anything else that cannot be replayed faithfully.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ARCHIVE_DB = REPO / "var" / "tasks_db" / "tasks.sqlite"
ARCHIVE_SPECS = REPO / "var" / "tasks_db" / "specs"
MAC_FRAMEWORKS = ("swift_test", "xcodebuild_test")

# `path/File.swift:162:1: error: message`
_SWIFT_ERROR_RE = re.compile(r"^(?P<file>[^\s:][^:\n]*):(?P<line>\d+):\d+: error: (?P<msg>.+)$",
                             re.MULTILINE)
# pytest's collection or assertion error lines: `E   NameError: …`
_PY_ERROR_RE = re.compile(r"^E\s+(?P<msg>\w+Error: .+)$", re.MULTILINE)
_REPO_IMPORT_FAULT = re.compile(r"ModuleNotFoundError: No module named 'coding_model_(autonomous|server)'")


@dataclass
class Candidate:
    kind: str                     # "near_miss" | "done_first" | "retry"
    spec_id: str
    retry: int                    # the attempt the case replays
    framework: str
    repo: str | None
    archived_agent: str | None    # who ran that attempt in the archive
    archived_outcome: str         # what that attempt led to
    cutoff: str                   # the database is rebuilt as it stood before this instant
    snapshot: str | None          # retry_history entry holding the state before the attempt
    errors: list = field(default_factory=list)   # [(file, line, msg)] of the rejection
    gate_id: str | None = None
    spec_status: str | None = None  # how a retry's spec ended
    excluded: str | None = None   # why it cannot be a case, when it cannot


def _attempts(conn, spec_id: str) -> list[tuple[str, int, str, str]]:
    """(created_at, retry, agent, task_id) of every implementer attempt, in order."""
    out = []
    for created, task_id, payload in conn.execute(
            "SELECT created_at, task_id, payload_json FROM events WHERE spec_id=? "
            "AND kind='attempt_planned' ORDER BY created_at", (spec_id,)):
        p = json.loads(payload or "{}")
        if p.get("role") == "implementer":
            out.append((created, int(p.get("retry", 0)), p.get("agent"), task_id))
    return out


def _gates_after(conn, task_id: str, after: str) -> list[tuple[str, str, str]]:
    return conn.execute(
        "SELECT created_at, status, substr(reviewer_notes, 1, 80) FROM review_gates "
        "WHERE task_id=? AND gate_type='code_review' AND created_at > ? "
        "ORDER BY created_at", (task_id, after)).fetchall()


def _outcome(conn, task_id: str, started: str, next_start: str | None) -> str:
    """What the attempt that started at *started* led to, from its code-review gate."""
    for created, status, notes in _gates_after(conn, task_id, started):
        if next_start and created >= next_start:
            break
        if status == "approved":
            return "approved"
        if status == "rejected":
            notes = notes or ""
            if "does not compile" in notes:
                return "rejected:compile"
            if "could not be applied" in notes:
                return "rejected:edits"
            return "rejected:other"
        return f"gate:{status}"
    return "no_gate"


def _framework(spec_dir: Path) -> tuple[str, str | None]:
    import yaml
    try:
        ts = (yaml.safe_load((spec_dir / "plan.yaml").read_text()) or {}).get("test_strategy") or {}
    except (OSError, ValueError):
        return "", None
    return str(ts.get("framework") or ""), ts.get("repo")


def build_errors(snapshot: Path, framework: str) -> list[tuple[str, int, str]]:
    """Distinct (file, line, message) compiler errors in the attempt's build output."""
    from coding_model_autonomous.diagnostics import repo_relative
    text = ""
    for name in ("build_failure.txt", "build_check_output.txt", "test_output.txt"):
        p = snapshot / name
        if p.is_file():
            text += p.read_text(errors="replace") + "\n"
    if framework in MAC_FRAMEWORKS:
        found = {(repo_relative(m["file"]), int(m["line"]), m["msg"].strip())
                 for m in _SWIFT_ERROR_RE.finditer(text)}
    else:
        found = {("", 0, m["msg"].strip()) for m in _PY_ERROR_RE.finditer(text)}
    return sorted(found)


def near_misses(conn) -> list[Candidate]:
    out = []
    gates = conn.execute(
        "SELECT id, spec_id, task_id, created_at FROM review_gates WHERE gate_type='code_review' "
        "AND status='rejected' AND reviewer_notes LIKE '%does not compile%' ORDER BY created_at").fetchall()
    for gate_id, spec_id, task_id, gate_at in gates:
        spec_dir = ARCHIVE_SPECS / spec_id
        attempts = _attempts(conn, spec_id)
        before = [a for a in attempts if a[0] < gate_at]
        if before:
            r = before[-1][1]
            after = [a for a in attempts if a[0] > gate_at]
        else:
            # Before 2026-09-13 attempts were not recorded as events. The
            # daemon snapshots attempt r as retry_<r> the moment attempt r+1
            # starts, seconds after the rejection, so the first snapshot
            # written after the gate is the rejected attempt's.
            found = _snapshot_after(spec_dir, gate_at)
            if found is None:
                out.append(Candidate(kind="near_miss", spec_id=spec_id, retry=-1, framework="",
                                     repo=None, archived_agent=None, archived_outcome="",
                                     cutoff=gate_at, snapshot=None, gate_id=gate_id,
                                     excluded="no attempt record and no snapshot after the gate"))
                continue
            r, started = found
            agent = _agent_after(conn, task_id, started)
            after = [(started, r + 1, agent, task_id)]
            later = _snapshot_after(spec_dir, started, after_index=r)
            if later is not None:
                after.append((later[1], r + 2, None, task_id))
        nxt = after[0] if after else None
        framework, repo = _framework(spec_dir)
        snapshot = spec_dir / "retry_history" / f"retry_{r}"
        c = Candidate(kind="near_miss", spec_id=spec_id, retry=r + 1, framework=framework,
                      repo=repo, archived_agent=nxt[2] if nxt else None,
                      archived_outcome=(_outcome(conn, task_id, nxt[0],
                                                 after[1][0] if len(after) > 1 else None)
                                        if nxt else "not_attempted"),
                      cutoff=nxt[0] if nxt else gate_at, snapshot=str(snapshot.relative_to(REPO)),
                      gate_id=gate_id)
        if not snapshot.is_dir():
            c.excluded = f"no snapshot retry_{r}"
        else:
            c.errors = build_errors(snapshot, framework)
            text = "".join((snapshot / n).read_text(errors="replace")
                           for n in ("build_failure.txt", "build_check_output.txt")
                           if (snapshot / n).is_file())
            files = {e[0] for e in c.errors}
            if framework == "pytest" and _REPO_IMPORT_FAULT.search(text):
                c.excluded = "pipeline fault: sandbox could not import the repository package (DEV-626)"
            elif not c.errors:
                c.excluded = "no compiler error found in the saved build output"
            elif len(c.errors) > 2 or len(files) > 1:
                c.excluded = f"{len(c.errors)} errors in {len(files)} file(s): not a near miss"
            elif framework in MAC_FRAMEWORKS and not _local_sha(snapshot):
                c.excluded = "no runner commit recorded in the snapshot's context"
        out.append(c)
    return out


def _snapshot_after(spec_dir: Path, at: str, after_index: int = -1):
    """(r, iso time) of the first retry_<r> snapshot written within ten
    minutes after *at* (and with r > *after_index*), or None."""
    from datetime import datetime, timedelta, timezone
    hist = spec_dir / "retry_history"
    if not hist.is_dir():
        return None
    t0 = datetime.fromisoformat(at)
    best = None
    for sub in hist.iterdir():
        if not (sub.is_dir() and sub.name.startswith("retry_") and sub.name[6:].isdigit()):
            continue
        r = int(sub.name[6:])
        if r <= after_index:
            continue
        t = datetime.fromtimestamp(sub.stat().st_mtime, tz=timezone.utc)
        if t0 - timedelta(seconds=5) <= t <= t0 + timedelta(minutes=10):
            if best is None or t < best[1]:
                best = (r, t)
    return (best[0], best[1].isoformat()) if best else None


def _agent_after(conn, task_id: str, at: str) -> str | None:
    row = conn.execute(
        "SELECT payload_json FROM events WHERE task_id=? AND kind='agent_ran' AND created_at > ? "
        "AND payload_json LIKE '%\"role\": \"implementer\"%' ORDER BY created_at LIMIT 1",
        (task_id, at)).fetchone()
    return json.loads(row[0]).get("agent") if row else None


def _local_sha(snapshot: Path) -> str | None:
    ctx = snapshot / "context.json"
    if not ctx.is_file():
        return None
    data = json.loads(ctx.read_text())
    return (data.get("ref_state") or {}).get("local_sha") or None


def done_firsts(conn) -> list[Candidate]:
    out = []
    for (spec_id,) in conn.execute("SELECT id FROM specs WHERE status='done' ORDER BY created_at"):
        attempts = _attempts(conn, spec_id)
        if not attempts:
            continue
        first = attempts[0]
        spec_dir = ARCHIVE_SPECS / spec_id
        framework, repo = _framework(spec_dir)
        snapshot = spec_dir / "retry_history" / "retry_0"
        c = Candidate(kind="done_first", spec_id=spec_id, retry=0, framework=framework, repo=repo,
                      archived_agent=first[2],
                      archived_outcome=_outcome(conn, first[3], first[0],
                                                attempts[1][0] if len(attempts) > 1 else None),
                      cutoff=first[0], snapshot=str(snapshot.relative_to(REPO)))
        if not snapshot.is_dir() and not (spec_dir / "design.md").is_file():
            c.excluded = "no snapshot and no design"
        elif framework in MAC_FRAMEWORKS and not (_local_sha(snapshot) if snapshot.is_dir()
                                                  else _local_sha(spec_dir)):
            c.excluded = "no runner commit recorded"
        elif framework not in MAC_FRAMEWORKS and framework != "pytest":
            c.excluded = f"framework {framework!r} not replayable yet"
        out.append(c)
    return out


def retries(conn, taken: set[tuple[str, int]]) -> list[Candidate]:
    """Every recorded retry of a finished spec that is not in *taken*."""
    out = []
    for spec_id, status in conn.execute(
            "SELECT id, status FROM specs WHERE status IN ('done', 'failed', 'cancelled') "
            "ORDER BY created_at"):
        attempts = _attempts(conn, spec_id)
        framework, repo = _framework(ARCHIVE_SPECS / spec_id)
        seen = set(taken)
        for i, (started, retry, agent, task_id) in enumerate(attempts):
            # An attempt requeued without a verdict is planned again under the
            # same number; the first is the one the snapshots describe.
            if retry < 1 or (spec_id, retry) in seen:
                continue
            seen.add((spec_id, retry))
            snapshot = ARCHIVE_SPECS / spec_id / "retry_history" / f"retry_{retry - 1}"
            after = attempts[i + 1][0] if i + 1 < len(attempts) else None
            c = Candidate(kind="retry", spec_id=spec_id, retry=retry, framework=framework,
                          repo=repo, archived_agent=agent,
                          archived_outcome=_outcome(conn, task_id, started, after),
                          cutoff=started, snapshot=str(snapshot.relative_to(REPO)),
                          spec_status=status)
            if not snapshot.is_dir():
                c.excluded = f"no snapshot retry_{retry - 1}"
            elif framework in MAC_FRAMEWORKS and not _local_sha(snapshot):
                c.excluded = "no runner commit recorded in the snapshot's context"
            elif framework not in MAC_FRAMEWORKS and framework != "pytest":
                c.excluded = f"framework {framework!r} not replayable yet"
            out.append(c)
    return out


def chosen(kept: list[Candidate], picks: list[dict]) -> list[dict]:
    """The golden-set rows for *picks*, in their order. A pick no kept
    candidate matches is an error: its state could not be rebuilt."""
    by_case = {f"{c.spec_id}:r{c.retry}": c for c in kept}
    unknown = [p["case"] for p in picks if p["case"] not in by_case]
    if unknown:
        raise SystemExit(f"not a kept candidate: {', '.join(unknown)}")
    if len({p["case"] for p in picks}) != len(picks):
        raise SystemExit("a case is listed twice")
    rows = []
    for p in picks:
        row = asdict(by_case[p["case"]])
        row.pop("excluded", None)
        rows.append({**row, **{k: v for k, v in p.items() if k != "case"}})
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--json", type=Path, help="write every candidate here")
    ap.add_argument("--write", type=Path, help="freeze the --cases in this file as a golden set")
    ap.add_argument("--cases", type=Path,
                    help='JSON list of what to freeze: {"case": "<spec id>:r<retry>", "note": …}')
    ap.add_argument("--version", type=int, help="the new set's version")
    ap.add_argument("--ticket", help="the ticket the set is frozen under")
    args = ap.parse_args(argv)
    sys.path.insert(0, str(REPO / "src"))
    conn = sqlite3.connect(f"file:{ARCHIVE_DB}?mode=ro", uri=True)
    cands = near_misses(conn) + done_firsts(conn)
    cands += retries(conn, {(c.spec_id, c.retry) for c in cands if not c.excluded})
    kept = [c for c in cands if not c.excluded]
    by = {}
    for c in cands:
        key = (c.kind, "kept" if not c.excluded else c.excluded.split(":")[0])
        by[key] = by.get(key, 0) + 1
    for (kind, what), n in sorted(by.items()):
        print(f"{kind:11} {n:4}  {what}")
    print(f"kept: {len(kept)}")
    if args.json:
        args.json.write_text(json.dumps([asdict(c) for c in cands], indent=1))
    if args.write:
        if not (args.cases and args.version and args.ticket):
            ap.error("--write needs --cases, --version and --ticket")
        if args.write.exists():
            raise SystemExit(f"{args.write} exists; a frozen set is never rewritten")
        cases = chosen(kept, json.loads(args.cases.read_text()))
        import hashlib
        tasks = REPO / "scripts" / "eval_tasks.json"
        golden = {
            "version": args.version,
            "frozen_on": __import__("datetime").date.today().isoformat(),
            "ticket": args.ticket,
            "definition": ("near_miss: the attempt after a 'does not compile' rejection whose build "
                           "output shows 1-2 compiler errors (deduplicated by file, line, message) "
                           "in one file; done_first: retry 0 of a DONE spec, from its approved "
                           "design; retry: any other later attempt of a finished spec. Pass = the pipeline's pre-gate build check passes."),
            "archive": str(ARCHIVE_DB.relative_to(REPO)),
            "cases": cases,
            "role_tasks": {"file": str(tasks.relative_to(REPO)),
                           "sha256": hashlib.sha256(tasks.read_bytes()).hexdigest(),
                           "roles": ["reviewer", "architect"]},
        }
        args.write.parent.mkdir(parents=True, exist_ok=True)
        args.write.write_text(json.dumps(golden, indent=1) + "\n")
        print(f"wrote {args.write}: {len(cases)} cases, "
              f"sha256 {hashlib.sha256(args.write.read_bytes()).hexdigest()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
