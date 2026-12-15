#!/usr/bin/env python3
"""DEV-1070: replay archived attempts with a known outcome through named reviewers.

    venv/bin/python scripts/replay_reviewer.py select [--out eval/reviewer_set_v2.json]
    venv/bin/python scripts/replay_reviewer.py run -a deep_reviewer -a gptoss_reviewer
        [--set FILE] [--out FILE] [--only CLASS ...] [--limit N]
    venv/bin/python scripts/replay_reviewer.py report FILE [FILE ...]

The implementer has the golden set; this is the same idea for the reviewer.
A case is one implementer attempt as it stood at its code-review gate, with
what a person (or the build check) then decided about it:

    good        the gate was approved on a green suite, it was the spec's last
                code-review gate, and the spec was delivered
    bad_green   the suite was green and the gate was still rejected: the
                defect was one only a reader could find
    bad_tests   the attempt compiled and its tests failed

An attempt that does not build never reaches a code-review gate (the pipeline
sends it back itself), so there is no such class.

Each reviewer gets the prompt the pipeline would send for that attempt
(``build_reviewer_message``, cut to the agent's window by the same allocator),
and its answer goes through ``parse_reviewer_response``. A reviewer is right
when it says FAIL on a bad case and PASS on a good one.

What this does not measure:

* In production the reviewer runs AFTER the code-review gate, so it normally
  sees only attempts a person approved. The bad cases ask what it would have
  said had the gate not been there.
* The reviewer reads code and cannot run it. ``bad_tests`` cases were found
  by running the suite, and the failure can lie in the attempt's own tests.
  ``bad_green`` cases were found by reading, which is the reviewer's own job.
* A gate rejects the whole attempt, tests included, and often for something
  the reviewer is not placed to see. ``eval/reviewer_set_kinds.json`` labels
  each bad case by where its defect lies; ``report`` scores the ``source``
  cases apart, and those are the ones a PASS gets wrong.
* Only the verdict is scored. Whether a FAIL named the real defect is for a
  person to read: every review is kept under ``<out>.reviews/<agent>/``, and a
  rejected case carries the gate's notes.
* The tests the reviewer writes are kept and not run.

Read-only against the archive and the live database. The model calls go to
the live server, so ``run`` waits while a spec is in flight.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import re
import signal
import sqlite3
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))

import replay_synthesis as rs  # noqa: E402  (shared archive paths and env loading)

# Settings read the environment at import time, so it is loaded before any
# coding_model module is imported (they are all imported inside functions).
rs.load_env()

ARCHIVE_DB = rs.ARCHIVE_DB
ARCHIVE_SPECS = rs.ARCHIVE_SPECS
CASE_SET = REPO / "eval" / "reviewer_set_v2.json"
CASE_KINDS = REPO / "eval" / "reviewer_set_kinds.json"
CLASSES = ("good", "bad_green", "bad_tests")
# Where a bad case's defect lies, labelled by hand in CASE_KINDS. Only "source"
# is a miss when the reviewer passes it: it replaces the attempt's tests with
# its own, takes the spec as given, and is shown neither a diff nor a test run.
KINDS = ("source", "tests", "spec", "unseen")
# A spec contributes at most this many cases of each truth, so one long-running
# spec with ten rejected retries cannot become a tenth of the set.
PER_SPEC = {"good": 1, "bad": 2}

_RETRY_RE = re.compile(r"^Retry: (\d+)", re.MULTILINE)
_BUILD_RE = re.compile(r"^Build check: (.*)$", re.MULTILINE)
_FILE_RE = re.compile(r"^- `([^`]+)`", re.MULTILINE)
_STATED_VERDICT_RE = re.compile(r"###\s*Verdict\s*\n+\s*(PASS|FAIL)", re.IGNORECASE)

_stop = False


def _on_signal(signum, frame):
    global _stop
    _stop = True


# ── selection ───────────────────────────────────────────────────────────────

def build_class(build_line: str) -> str | None:
    """What the gate's own "Build check:" line says happened; None when the
    gate predates that line or it says something this cannot place."""
    if "compiled and the suite passed" in build_line:
        return "green"
    if "compiled" in build_line and "failing tests" in build_line:
        return "tests"
    return None                               # inconclusive, or crashed before a test reported


def snapshot_dir(spec_dir: Path, retry: int, files: list[str], *, last: bool) -> Path | None:
    """Where the attempt's files are: its retry snapshot when the attempt was
    retried, the workspace itself when it was the last one. Only the last
    attempt may be read from the workspace: for an earlier one the workspace
    holds a later attempt's files, and a file missing from the snapshot can be
    the very defect the attempt was rejected for."""
    snap = spec_dir / "retry_history" / f"retry_{retry}"
    cand = snap if snap.is_dir() or not last else spec_dir
    return cand if files and all((cand / f).is_file() for f in files) else None


def _readable(path: Path) -> bool:
    try:
        path.read_text(encoding="utf-8")
        return True
    except (UnicodeDecodeError, OSError):
        return False


def _framework(snap: Path) -> str:
    import yaml
    try:
        plan = yaml.safe_load((snap / "plan.yaml").read_text()) or {}
    except (OSError, yaml.YAMLError):
        return "pytest"
    strategy = plan.get("test_strategy") if isinstance(plan, dict) else None
    return (strategy or {}).get("framework", "pytest") if isinstance(strategy, dict) else "pytest"


def select(db_path: Path = ARCHIVE_DB, specs_dir: Path = ARCHIVE_SPECS) -> list[dict]:
    """Every code-review gate that can be a case, newest first, capped per spec."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        spec_status = dict(conn.execute("SELECT id, status FROM specs"))
        gates = conn.execute(
            "SELECT id, spec_id, status, reviewer_notes, responded_by_kind, prompt_md, "
            "created_at FROM review_gates WHERE gate_type = 'code_review' "
            "AND status IN ('approved', 'rejected') ORDER BY created_at DESC").fetchall()
    finally:
        conn.close()
    last_gate = {}
    for gate_id, spec_id, *_ in reversed(gates):
        last_gate[spec_id] = gate_id          # ascending pass: the last one wins

    cases, taken, seen = [], collections.Counter(), set()
    for gate_id, spec_id, status, notes, by, prompt, created in gates:
        prompt = prompt or ""
        retry_m, build_m = _RETRY_RE.search(prompt), _BUILD_RE.search(prompt)
        if not retry_m or not build_m:
            continue                          # a gate from before these lines existed
        retry, built = int(retry_m.group(1)), build_class(build_m.group(1))
        if built is None or (spec_id, retry) in seen:
            continue
        files = _FILE_RE.findall(prompt.split("<details>")[0])
        snap = snapshot_dir(specs_dir / spec_id, retry, files,
                            last=last_gate[spec_id] == gate_id)
        if snap is None or not all(_readable(snap / f) for f in files):
            continue
        if not (snap / "spec.md").is_file() or not (snap / "design.md").is_file():
            continue
        if status == "approved":
            if not (built == "green" and spec_status.get(spec_id) == "done"
                    and last_gate[spec_id] == gate_id):
                continue
            truth, cls = "good", "good"
        else:
            truth, cls = "bad", f"bad_{built}"
        if taken[(spec_id, truth)] >= PER_SPEC[truth]:
            continue
        taken[(spec_id, truth)] += 1
        seen.add((spec_id, retry))
        digest = hashlib.sha256()
        for f in sorted(files):
            digest.update(f.encode() + b"\0" + (snap / f).read_bytes() + b"\0")
        cases.append({
            "case": f"{spec_id}:r{retry}", "spec_id": spec_id, "retry": retry,
            "gate_id": gate_id, "gate_at": created, "truth": truth, "class": cls,
            "framework": _framework(snap), "files": files,
            "snapshot": str(snap.relative_to(specs_dir)),
            "files_sha256": digest.hexdigest(),
            "build_line": build_m.group(1)[:200],
            "answered_by": by, "gate_notes": (notes or "")[:2000],
        })
    return cases


# ── one replay ──────────────────────────────────────────────────────────────

# The name plans use for this repository, whatever a checkout's directory is called.
SELF_REPO = "coding-model-server"


def _self_target(snap: Path) -> bool:
    plan = snap / "plan.yaml"
    if not plan.is_file():
        return False
    m = re.search(r"^\s*repo:\s*[\"']?([^\s\"']+)", plan.read_text(), re.M)
    return bool(m) and m.group(1) == SELF_REPO


def base_versions(case: dict, snap: Path, specs_dir: Path) -> dict[str, str]:
    """The repository's version of the case's files as the attempt found them.

    From the context the pipeline persisted, when the spec is recent enough
    to have one. An older attempt against this repository is read from git at
    the last commit before its gate opened. The snapshot's ``.repo_overlay``
    is not a base: it is the repository with the attempt already applied.
    """
    from coding_model_autonomous import context as _context

    base = (_context.repository_versions(snap)
            or _context.repository_versions(specs_dir / case["spec_id"]))
    if base or not _self_target(snap):
        return base
    rev = subprocess.run(
        ["git", "-C", str(REPO), "rev-list", "-1", f"--before={case['gate_at']}", "main"],
        capture_output=True, text=True).stdout.strip()
    if not rev:
        return {}
    for f in case["files"]:
        shown = subprocess.run(["git", "-C", str(REPO), "show", f"{rev}:{f}"],
                               capture_output=True, text=True)
        if shown.returncode == 0:
            base[f] = shown.stdout
    return base


def reviewer_messages(case: dict, agent: str, specs_dir: Path | None = None):
    """The reviewer prompt for *case*, cut to *agent*'s window the way
    reviewer_stage does it. Returns (messages, dropped paths)."""
    from coding_model_autonomous import context as _context, settings
    from coding_model_autonomous.messages import (
        build_reviewer_message, reviewer_change_summary)
    from coding_model_server.daemon import budgeting

    specs_dir = specs_dir or ARCHIVE_SPECS
    snap = specs_dir / case["snapshot"]
    spec_md = (snap / "spec.md").read_text()
    design_md = (snap / "design.md").read_text()
    files = [(f, (snap / f).read_text()) for f in case["files"]]

    summary = reviewer_change_summary(
        files, base_versions(case, snap, specs_dir), case["framework"])

    def prompt(shown, omitted=None):
        return build_reviewer_message(spec_md, design_md, shown,
                                      test_framework=case["framework"], omitted_code=omitted,
                                      change_summary=summary)

    alloc = budgeting._prompt_budget(
        case["spec_id"], "reviewer",
        fixed_chars=budgeting._message_chars(prompt([])),
        completion_tokens=settings.REVIEWER_MAX_TOKENS, agent=agent,
        sections=[_context.Section("code", files, settings.PRIOR_ARTIFACTS_MAX_CHARS)])
    dropped = alloc.dropped("code")
    return prompt(alloc.files("code"), dropped), [p for p in (dropped or [])]


def replay(case: dict, agent: str, reviews_dir: Path | None = None) -> dict:
    from coding_model_autonomous import _http
    from coding_model_autonomous.parsers import ParseError, parse_reviewer_response

    row = {"case": case["case"], "class": case["class"], "truth": case["truth"],
           "agent": agent, "framework": case["framework"],
           "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    t0 = time.monotonic()
    try:
        messages, dropped = reviewer_messages(case, agent)
        row["prompt_chars"] = sum(len(m["content"]) for m in messages)
        row["files_not_shown"] = dropped
        meta: dict = {}
        raw = _http.call_agent("reviewer", messages, agent=agent, meta=meta)
    except Exception as e:  # noqa: BLE001  a refused or failed call is a result, not a crash
        row.update(status="error", error=f"{type(e).__name__}: {e}"[:400],
                   wall_s=round(time.monotonic() - t0, 1))
        return row
    row.update(wall_s=round(time.monotonic() - t0, 1),
               prompt_tokens=meta.get("prompt_tokens"),
               completion_tokens=meta.get("completion_tokens"),
               finish_reason=meta.get("finish_reason"))
    if reviews_dir is not None:
        path = reviews_dir / agent / f"{case['case'].replace(':', '-')}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(raw)
    stated = _STATED_VERDICT_RE.search(raw)
    row["stated_verdict"] = stated.group(1).upper() if stated else None
    result = parse_reviewer_response(raw)
    if isinstance(result, ParseError):
        # In production an unparseable review is re-run; here it is one draw.
        row.update(status="unparsed", parse_error=result.reason[:300])
        return row
    # The parser turns a PASS without resolvable evidence into a FAIL, so the
    # verdict the pipeline acts on can differ from the one the model wrote.
    row.update(status="scored", verdict=result.verdict,
               test_files=[p for p, _ in result.test_files],
               correct=(result.verdict == "FAIL") == (case["truth"] == "bad"))
    return row


# ── batch ───────────────────────────────────────────────────────────────────

def in_flight(db: Path | None = None) -> list[str]:
    conn = sqlite3.connect(f"file:{db or ARCHIVE_DB}?mode=ro", uri=True)
    try:
        return [r[0] for r in conn.execute(
            "SELECT id FROM specs WHERE status NOT IN ('done', 'failed', 'cancelled')")]
    finally:
        conn.close()


def done_keys(out: Path) -> set[tuple[str, str]]:
    """(agent, case) pairs already answered. An errored call is tried again."""
    keys = set()
    if out.is_file():
        for line in out.read_text().splitlines():
            if line.strip():
                row = json.loads(line)
                if row.get("status") != "error":
                    keys.add((row["agent"], row["case"]))
    return keys


def run(agents: list[str], cases: list[dict], out: Path, *, poll_s: float = 60,
        log=print) -> int:
    done = done_keys(out)
    todo = [(a, c) for a in agents for c in cases if (a, c["case"]) not in done]
    log(f"{len(todo)} replay(s) to do, {len(done)} already in {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    reviews = out.with_suffix(".reviews")
    for n, (agent, case) in enumerate(todo, 1):
        announced = False
        while not _stop and (busy := in_flight()):
            if not announced:
                log(f"pipeline busy ({', '.join(busy)}); waiting")
                announced = True
            time.sleep(poll_s)
        if _stop:
            log("stopped")
            return 130
        row = replay(case, agent, reviews)
        with out.open("a") as f:
            f.write(json.dumps(row) + "\n")
        shown = row.get("verdict") or row.get("status")
        mark = {True: "right", False: "WRONG"}.get(row.get("correct"), "-")
        log(f"[{n}/{len(todo)}] {agent} {case['case']} ({case['class']}): "
            f"{shown} {mark}  ({row['wall_s']} s)")
    return 0


# ── report ──────────────────────────────────────────────────────────────────

def load_rows(paths: list[Path]) -> list[dict]:
    """The latest row per (agent, case) across *paths*."""
    latest = {}
    for path in paths:
        for line in path.read_text().splitlines():
            if line.strip():
                row = json.loads(line)
                latest[(row["agent"], row["case"])] = row
    return list(latest.values())


def load_kinds(path: Path | None = None) -> dict[str, str]:
    path = path or CASE_KINDS
    return json.loads(path.read_text())["kinds"] if path.is_file() else {}


def summarize(rows: list[dict], kinds: dict[str, str] | None = None) -> dict:
    """Per agent: right/scored per class, unparsed and errored counts, median wall."""
    out: dict = {}
    for agent in sorted({r["agent"] for r in rows}):
        mine = [r for r in rows if r["agent"] == agent]
        per_class = {}
        for cls in CLASSES:
            scored = [r for r in mine if r["class"] == cls and r["status"] == "scored"]
            if any(r["class"] == cls for r in mine):
                per_class[cls] = {"right": sum(r["correct"] for r in scored),
                                  "scored": len(scored)}
        walls = [r["wall_s"] for r in mine if r["status"] != "error"]
        source = [r for r in mine if r["status"] == "scored"
                  and (kinds or {}).get(r["case"]) == "source"]
        out[agent] = {
            "classes": per_class,
            "source": {"right": sum(r["correct"] for r in source), "scored": len(source)},
            "unparsed": sum(r["status"] == "unparsed" for r in mine),
            "errors": sum(r["status"] == "error" for r in mine),
            "median_wall_s": round(statistics.median(walls), 1) if walls else None,
        }
    return out


def overlap(rows: list[dict], a: str, b: str, only: set[str] | None = None) -> dict:
    """On the bad cases both reviewers scored: who caught what. The diversity
    question is the ``only_*`` counts: defects one family sees and the other
    does not."""
    by = {(r["agent"], r["case"]): r for r in rows
          if r["status"] == "scored" and r["truth"] == "bad"
          and (only is None or r["case"] in only)}
    cases = sorted({c for (ag, c) in by if ag == a} & {c for (ag, c) in by if ag == b})
    both = [c for c in cases if by[(a, c)]["correct"] and by[(b, c)]["correct"]]
    only_a = [c for c in cases if by[(a, c)]["correct"] and not by[(b, c)]["correct"]]
    only_b = [c for c in cases if by[(b, c)]["correct"] and not by[(a, c)]["correct"]]
    neither = [c for c in cases if not by[(a, c)]["correct"] and not by[(b, c)]["correct"]]
    return {"cases": len(cases), "both": len(both), f"only_{a}": only_a,
            f"only_{b}": only_b, "neither": neither}


def print_report(rows: list[dict], kinds: dict[str, str] | None = None) -> None:
    kinds = load_kinds() if kinds is None else kinds
    source = {c for c, k in kinds.items() if k == "source"}
    summary = summarize(rows, kinds)
    print(f"{'agent':22} " + " ".join(f"{c:>10}" for c in CLASSES)
          + "     source  unparsed errors  median s")
    for agent, s in summary.items():
        cells = []
        for cls in CLASSES:
            c = s["classes"].get(cls)
            cells.append(f"{c['right']}/{c['scored']}" if c else "-")
        src = f"{s['source']['right']}/{s['source']['scored']}"
        print(f"{agent:22} " + " ".join(f"{c:>10}" for c in cells)
              + f" {src:>10}  {s['unparsed']:>8} {s['errors']:>6}  {s['median_wall_s']}")
    print("\nright = PASS on good, FAIL on bad; unparsed and errored calls are not scored")
    print("source = bad cases whose defect is in a source file the reviewer was shown "
          "(a subset of the two bad columns)")
    agents = list(summary)
    for i, a in enumerate(agents):
        for b in agents[i + 1:]:
            o = overlap(rows, a, b, source or None)
            print(f"\n{'source' if source else 'bad'} cases scored by both {a} and {b}: "
                  f"{o['cases']}")
            print(f"  caught by both {o['both']}, by neither {len(o['neither'])}")
            print(f"  only {a}: {len(o[f'only_{a}'])}  {' '.join(o[f'only_{a}'])}")
            print(f"  only {b}: {len(o[f'only_{b}'])}  {' '.join(o[f'only_{b}'])}")


# ── entry ───────────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    global ARCHIVE_DB, ARCHIVE_SPECS
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--archive", type=Path, default=ARCHIVE_DB.parent,
                    help="the tasks_db directory to read (default: this checkout's)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("select", help="write the case set from the archive")
    s.add_argument("--out", type=Path, default=CASE_SET)
    r = sub.add_parser("run", help="replay the case set through reviewers")
    r.add_argument("-a", "--agent", action="append", required=True)
    r.add_argument("--set", type=Path, default=CASE_SET)
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("--only", nargs="*", choices=CLASSES)
    r.add_argument("--limit", type=int, help="at most N cases per class")
    p = sub.add_parser("report", help="score result files")
    p.add_argument("files", nargs="+", type=Path)
    a = ap.parse_args(argv)
    ARCHIVE_DB, ARCHIVE_SPECS = a.archive / "tasks.sqlite", a.archive / "specs"

    if a.cmd == "select":
        cases = select(ARCHIVE_DB, ARCHIVE_SPECS)
        a.out.write_text(json.dumps({
            "version": 2,
            "selected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "per_spec_cap": PER_SPEC, "cases": cases}, indent=1) + "\n")
        counts = collections.Counter(c["class"] for c in cases)
        print(f"{len(cases)} cases -> {a.out}: "
              + ", ".join(f"{counts[c]} {c}" for c in CLASSES))
        return 0
    if a.cmd == "report":
        print_report(load_rows(a.files))
        return 0

    from coding_model_server.config import Config
    unknown = [ag for ag in a.agent if ag not in Config.AGENTS]
    if unknown:
        ap.error(f"unknown agent(s): {', '.join(unknown)}")
    cases = json.loads(a.set.read_text())["cases"]
    if a.only:
        cases = [c for c in cases if c["class"] in a.only]
    if a.limit:
        kept, n = [], collections.Counter()
        for c in cases:
            if n[c["class"]] < a.limit:
                n[c["class"]] += 1
                kept.append(c)
        cases = kept
    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)
    return run(a.agent, cases, a.out)


if __name__ == "__main__":
    sys.exit(main())
