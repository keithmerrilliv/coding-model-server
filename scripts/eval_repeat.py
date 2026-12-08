#!/usr/bin/env python3
"""DEV-978: repeated runs of the golden set through named agents.

    venv/bin/python scripts/eval_repeat.py -a implementer -a moe_implementer \\
        [--runs 3] [--kind near_miss --kind done_first] [--out FILE]

Each (agent, case, run) is one ``replay_implementer.replay`` and one JSONL row,
appended as soon as it finishes, so a run that is stopped loses at most the
replay in progress, and a restart with the same --out skips every row already
written. Agents run one after another, each through every case, so the model
loads once per agent rather than once per case.

The pipeline comes first: before every replay the live database is checked,
and while any spec is in flight the batch waits (client work, in particular,
must never queue behind an evaluation). Scratch directories are removed after
each replay.

``scripts/eval_report.py`` turns the rows into pass rates with intervals.
"""
from __future__ import annotations

import argparse
import json
import shutil
import signal
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import replay_implementer as ri  # noqa: E402  (loads the environment first)

TERMINAL = ("done", "failed", "cancelled")
_stop = False


def _on_signal(signum, frame):
    global _stop
    _stop = True


def in_flight(db: Path = ri.ARCHIVE_DB) -> list[str]:
    """Specs the live pipeline is working on."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        marks = ",".join("?" * len(TERMINAL))
        return [r[0] for r in conn.execute(
            f"SELECT id FROM specs WHERE status NOT IN ({marks})", TERMINAL)]
    finally:
        conn.close()


def done_keys(out: Path, tiers: "dict[str, list[str]] | None" = None) -> set[tuple[str, str, int]]:
    """The (agent, case, run) keys already answered in *out*.

    DEV-1036: an ``ineligible`` row written before its agent had window tiers
    (it has no ``tiers_tried``) is not an answer any more, since a larger
    window may now hold the case, so it is left out and the replay runs again.
    The report reads the later row for a key.
    """
    if tiers is None:
        from coding_model_server.roster import IMPLEMENTER_WINDOW_TIERS as tiers
    keys = set()
    if out.is_file():
        for line in out.read_text().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            key = (row["agent"], row["case"], int(row["run"]))
            if (row.get("status") == "ineligible" and tiers.get(row["agent"])
                    and "tiers_tried" not in row):
                keys.discard(key)
                continue
            keys.add(key)
    return keys


def plan(agents: list[str], cases: list[dict], runs: int,
         done: set[tuple[str, str, int]]) -> list[tuple[str, dict, int]]:
    """Every (agent, case, run) still to do, agent by agent."""
    todo = []
    for agent in agents:
        for run in range(runs):
            for case in cases:
                key = (agent, f"{case['spec_id']}:r{case['retry']}", run)
                if key not in done:
                    todo.append((agent, case, run))
    return todo


def wait_until_idle(poll_s: float, log=print) -> None:
    announced = False
    while not _stop:
        busy = in_flight()
        if not busy:
            return
        if not announced:
            log(f"pipeline busy ({', '.join(busy)}); waiting")
            announced = True
        time.sleep(poll_s)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("-a", "--agent", action="append", required=True)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--kind", action="append", choices=("near_miss", "done_first"))
    ap.add_argument("--golden", type=Path, default=ri.GOLDEN)
    ap.add_argument("--out", type=Path,
                    default=REPO / "var" / "eval_runs" / "golden_v1.jsonl")
    ap.add_argument("--scratch", type=Path, default=REPO / "var" / "eval_runs" / "scratch")
    ap.add_argument("--poll", type=float, default=60.0)
    args = ap.parse_args(argv)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    golden = json.loads(args.golden.read_text())
    cases = [c for c in golden["cases"] if not args.kind or c["kind"] in args.kind]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    todo = plan(args.agent, cases, args.runs, done_keys(args.out))
    print(f"{len(todo)} replay(s) to run → {args.out}", flush=True)
    for i, (agent, case, run) in enumerate(todo, 1):
        wait_until_idle(args.poll, log=lambda m: print(m, flush=True))
        if _stop:
            print("stopped; rerun with the same --out to resume", flush=True)
            return 1
        started = datetime.now(timezone.utc).isoformat()
        row = ri.replay(case, agent, args.scratch)
        row.update(run=run, started_at=started, golden_version=golden["version"])
        for c in row.get("calls", []):
            c.pop("prompt_sha256", None)
        with args.out.open("a") as fh:
            fh.write(json.dumps(row) + "\n")
        shutil.rmtree(args.scratch / f"{case['spec_id']}-r{case['retry']}", ignore_errors=True)
        print(f"[{i}/{len(todo)}] {agent} {row['case']} run {run}: "
              f"{row.get('result') or row['status']} {row.get('failure') or ''} "
              f"({row.get('wall_s', 0)} s)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
