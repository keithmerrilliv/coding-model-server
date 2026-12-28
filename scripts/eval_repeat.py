#!/usr/bin/env python3
"""DEV-978: repeated runs of the golden set through named agents.

    venv/bin/python scripts/eval_repeat.py -a implementer -a ornith \\
        [--runs 3] [--kind near_miss --kind done_first] [--out FILE]

Each (agent, case, run) is one ``replay_implementer.replay`` and one JSONL row,
appended as soon as it finishes, so a run that is stopped loses at most the
replay in progress, and a restart with the same --out skips every row already
written. Agents run one after another, each through every case, so the model
loads once per agent rather than once per case.

The pipeline comes first: before every replay the live database is checked,
and while any spec is in flight the batch waits (client work, in particular,
must never queue behind an evaluation). Scratch directories are removed after
each replay; a failed replay's response, files and check output are kept first
(DEV-1044), under ``<out>.failed/<agent>/<case>-run<N>/`` unless --keep-failed
names another place or --discard-failed is given.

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
    The report reads the later row for a key. A replay whose build check
    never ran the code is no answer either.
    """
    if tiers is None:
        from coding_model_autonomous.settings import IMPLEMENTER_WINDOW_TIERS as tiers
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
            if row.get("reason") in (ri.NO_VERDICT, "runner unreachable"):
                keys.discard(key)
                continue
            keys.add(key)
    return keys


def plan(agents: list[str], cases: list[dict], runs: int,
         done: set[tuple[str, str, int]]) -> list[tuple[str, dict, int]]:
    """Every (agent, case, run) still to do, agent by agent. A case may cap its
    own repeats (``runs``): a control that never passes says so once."""
    todo = []
    for agent in agents:
        for run in range(runs):
            for case in cases:
                key = (agent, f"{case['spec_id']}:r{case['retry']}", run)
                if key not in done and run < case.get("runs", runs):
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


# DEV-1044: what is kept of a failed replay. The attempt's own files are
# small; the repository overlay and the earlier attempts are the archive's and
# are left out, and a build log (1.2 MB from xcodebuild) keeps its two ends.
KEEP_SKIP_DIRS = (".repo_overlay", "retry_history", ".git", "__pycache__")
KEEP_FILE_BYTES = 256 * 1024
KEEP_TOTAL_BYTES = 8 * 1024 * 1024


def keep_failed(case_scratch: Path, spec_id: str, dest: Path) -> "Path | None":
    """Copy a failed replay's spec directory to *dest* before the scratch is
    removed: the model's response, the files it wrote and the check's output.

    One sub-directory per agent that ran (a window tier is its own agent).
    A file over KEEP_FILE_BYTES keeps its first and last halves around a
    marker; copying stops at KEEP_TOTAL_BYTES. Returns *dest*, or None when
    the replay left nothing to keep. Never raises: evidence is a courtesy and
    must not cost the row.
    """
    total = 0
    try:
        for spec_dir in sorted(case_scratch.glob(f"*/ws/{spec_id}")):
            ran_as = spec_dir.parent.parent.name
            for src in sorted(spec_dir.rglob("*")):
                rel = src.relative_to(spec_dir)
                if not src.is_file() or src.is_symlink() or set(rel.parts) & set(KEEP_SKIP_DIRS):
                    continue
                data = src.read_bytes()
                if len(data) > KEEP_FILE_BYTES:
                    half = KEEP_FILE_BYTES // 2
                    cut = len(data) - KEEP_FILE_BYTES
                    data = (data[:half] + f"\n\n[... {cut} bytes cut (DEV-1044) ...]\n\n".encode()
                            + data[-half:])
                if total + len(data) > KEEP_TOTAL_BYTES:
                    return dest if total else None
                out = dest / ran_as / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(data)
                total += len(data)
    except OSError as exc:
        print(f"could not keep the failed replay: {exc}", flush=True)
    return dest if total else None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("-a", "--agent", action="append", required=True)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--kind", action="append", choices=("near_miss", "done_first", "retry"))
    ap.add_argument("--golden", type=Path, default=ri.GOLDEN)
    ap.add_argument("--out", type=Path,
                    default=REPO / "var" / "eval_runs" / "golden_v1.jsonl")
    ap.add_argument("--scratch", type=Path, default=REPO / "var" / "eval_runs" / "scratch")
    ap.add_argument("--poll", type=float, default=60.0)
    ap.add_argument("--keep-failed", type=Path, default=None, metavar="DIR",
                    help="where a failed replay's response and test output are kept "
                         "(default: <out>.failed/ beside --out)")
    ap.add_argument("--discard-failed", action="store_true",
                    help="keep nothing from failed replays")
    args = ap.parse_args(argv)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    golden = json.loads(args.golden.read_text())
    cases = [c for c in golden["cases"] if not args.kind or c["kind"] in args.kind]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if args.discard_failed:
        args.keep_failed = None
    elif args.keep_failed is None:
        args.keep_failed = args.out.with_name(args.out.stem + ".failed")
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
        case_scratch = args.scratch / f"{case['spec_id']}-r{case['retry']}"
        if args.keep_failed and row.get("result") == "fail":
            kept = keep_failed(case_scratch, case["spec_id"],
                               args.keep_failed / agent / f"{case['spec_id']}-r{case['retry']}-run{run}")
            if kept:
                row["kept"] = str(kept)
        with args.out.open("a") as fh:
            fh.write(json.dumps(row) + "\n")
        shutil.rmtree(case_scratch, ignore_errors=True)
        print(f"[{i}/{len(todo)}] {agent} {row['case']} run {run}: "
              f"{row.get('result') or row['status']} {row.get('failure') or ''} "
              f"({row.get('wall_s', 0)} s)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
