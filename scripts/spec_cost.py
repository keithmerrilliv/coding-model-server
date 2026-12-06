#!/usr/bin/env python3
"""What one spec cost: tokens, model minutes, wall-clock and energy (DEV-971).

    ./venv/bin/python scripts/spec_cost.py spec_a485a8c5 [spec_...]
    ./venv/bin/python scripts/spec_cost.py --since 2026-11-01 [--until ...]
    ./venv/bin/python scripts/spec_cost.py --all [--json]

Per spec, from the task database and the resource monitor's CSVs:

* tokens (prompt, completion) and model calls, by role, from `agent_ran` and
  the planner's `planner_ran`;
* model minutes, the sum of those calls' `duration_ms`;
* wall-clock from submission to the spec's last update, split into model
  calls, waiting at gates someone outside the daemon answered, and the rest
  (tests, builds, model swaps, queueing);
* energy in kWh, GPU and CPU separately, from `var/server_stats.csv*`
  integrated over the spec's window, split into active time and time spent
  waiting at those gates.

Every number carries its coverage. A missing number is printed as "n/m" (not
measured), never as zero:

* `agent_ran` telemetry (tokens, duration) exists only since DEV-528, so a
  call without it counts against token and model-minute coverage;
* the monitor samples every 5 s and keeps three rotated files, so its history
  starts in October 2026 and has gaps; energy coverage is the share of the
  window that has samples (a gap over 15 s is not covered);
* CPU watts are blank whenever RAPL is unreadable (scripts/enable_rapl_reading.sh),
  which is most of the history.

Not measured at all: the Mac runner's time (Swift and Xcode tests run there,
outside this host's monitor), and hosted judges. Energy is the whole host's
draw over the window: specs that overlap in time each count it in full, and the
report names the overlaps. Units are tokens and kWh; there is no price
(Keith, 2026-12-04).
"""
from __future__ import annotations

import argparse
import bisect
import csv
import json
import sqlite3
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = REPO_ROOT / "var" / "tasks_db" / "tasks.sqlite"
DEFAULT_STATS = REPO_ROOT / "var" / "server_stats.csv"
SAMPLE_INTERVAL_S = 5.0   # monitor_resources.py's period
MAX_SAMPLE_GAP_S = 15.0   # a longer gap between samples is a hole, not a slow tick
# Gates the daemon opens and answers itself are bookkeeping, not waiting.
_OUTSIDE_KINDS = {"human", "session", "policy", "script", "unknown", None}
TERMINAL = {"done", "failed", "cancelled", "rejected", "delivered"}


def _ts(s: Optional[str]) -> Optional[datetime]:
    """Parse an ISO timestamp; a naive one (the monitor's) is local time."""
    if not s:
        return None
    d = datetime.fromisoformat(s)
    return d.astimezone(timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)


def _float(s: str) -> Optional[float]:
    try:
        return float(s) if s not in ("", None) else None
    except ValueError:
        return None


# ── monitor samples ──────────────────────────────────────────────────────────

@dataclass
class Samples:
    t: list[float] = field(default_factory=list)          # epoch seconds, sorted
    gpu: list[Optional[float]] = field(default_factory=list)
    cpu: list[Optional[float]] = field(default_factory=list)
    unreadable_rows: int = 0  # torn by a crash mid-write (NUL padding), skipped

    @classmethod
    def load(cls, current: Path) -> "Samples":
        rows: list[tuple[float, Optional[float], Optional[float]]] = []
        bad = 0
        paths = sorted(current.parent.glob(current.name + ".*"), reverse=True) + [current]
        for p in paths:
            if not p.exists():
                continue
            with p.open(newline="", errors="replace") as f:
                for r in csv.DictReader(line.replace("\0", "") for line in f):
                    try:
                        ts = _ts(r.get("timestamp"))
                    except ValueError:
                        bad += 1
                        continue
                    if ts is None:
                        bad += 1
                        continue
                    rows.append((ts.timestamp(), _float(r.get("gpu_watts", "")),
                                 _float(r.get("cpu_watts", ""))))
        rows.sort()
        s = cls(unreadable_rows=bad)
        for t, g, c in rows:
            s.t.append(t)
            s.gpu.append(g)
            s.cpu.append(c)
        return s

    def integrate(self, start: float, end: float, which: str) -> tuple[float, float]:
        """(joules, covered seconds) of one sensor over [start, end).

        Each sample's reading holds until the next sample when that comes
        within MAX_SAMPLE_GAP_S, and for one SAMPLE_INTERVAL_S before a longer
        gap or the last sample; the rest of a gap, and any blank reading, is
        not covered and adds nothing."""
        vals = self.gpu if which == "gpu" else self.cpu
        joules = covered = 0.0
        if end <= start or not self.t:
            return 0.0, 0.0
        i = max(bisect.bisect_right(self.t, start) - 1, 0)
        while i < len(self.t) and self.t[i] < end:
            t0 = self.t[i]
            nxt = self.t[i + 1] if i + 1 < len(self.t) else None
            seg_end = (nxt if nxt is not None and nxt - t0 <= MAX_SAMPLE_GAP_S
                       else t0 + SAMPLE_INTERVAL_S)
            lo, hi = max(t0, start), min(seg_end, end)
            if hi > lo and vals[i] is not None:
                joules += vals[i] * (hi - lo)
                covered += hi - lo
            i += 1
        return joules, covered


# ── one spec ─────────────────────────────────────────────────────────────────

def _intervals_total(iv: list[tuple[float, float]]) -> float:
    total, cur_s, cur_e = 0.0, None, None
    for s, e in sorted(iv):
        if cur_e is None or s > cur_e:
            if cur_e is not None:
                total += cur_e - cur_s
            cur_s, cur_e = s, e
        else:
            cur_e = max(cur_e, e)
    if cur_e is not None:
        total += cur_e - cur_s
    return total


def _merge(iv: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for s, e in sorted(iv):
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def spec_cost(conn: sqlite3.Connection, spec_id: str, samples: Optional[Samples],
              now: Optional[datetime] = None) -> dict:
    spec = conn.execute("SELECT id, title, status, created_at, updated_at FROM specs "
                        "WHERE id = ?", (spec_id,)).fetchone()
    if spec is None:
        raise KeyError(spec_id)
    start = _ts(spec["created_at"])
    last_event = conn.execute("SELECT MAX(created_at) FROM events WHERE spec_id = ?",
                              (spec_id,)).fetchone()[0]
    if spec["status"] in TERMINAL:
        end = max(filter(None, (_ts(spec["updated_at"]), _ts(last_event))))
    else:
        end = now or datetime.now(timezone.utc)
    t0, t1 = start.timestamp(), end.timestamp()
    wall = max(t1 - t0, 0.0)

    # Model calls.
    calls = tokens_known = dur_known = 0
    prompt = completion = 0
    model_ms = 0
    by_role: dict[str, dict] = defaultdict(lambda: {"calls": 0, "prompt_tokens": 0,
                                                     "completion_tokens": 0, "model_s": 0.0})
    # The planner's calls are planner_ran events; every other role's are agent_ran.
    for (payload,) in conn.execute("SELECT payload_json FROM events WHERE spec_id = ? "
                                   "AND kind IN ('agent_ran', 'planner_ran')", (spec_id,)):
        p = json.loads(payload or "{}")
        if p.get("model_call") is False:
            continue  # bookkeeping recorded as agent_ran: delivery, guards, context
        calls += 1
        r = by_role[p.get("role") or "?"]
        r["calls"] += 1
        if p.get("prompt_tokens") is not None or p.get("completion_tokens") is not None:
            tokens_known += 1
            prompt += int(p.get("prompt_tokens") or 0)
            completion += int(p.get("completion_tokens") or 0)
            r["prompt_tokens"] += int(p.get("prompt_tokens") or 0)
            r["completion_tokens"] += int(p.get("completion_tokens") or 0)
        if p.get("duration_ms") is not None:
            dur_known += 1
            model_ms += int(p["duration_ms"])
            r["model_s"] += int(p["duration_ms"]) / 1000

    # Waiting at gates someone outside the daemon answered (or has not yet).
    waits: list[tuple[float, float]] = []
    for g in conn.execute("SELECT created_at, responded_at, responded_by_kind "
                          "FROM review_gates WHERE spec_id = ?", (spec_id,)):
        if g["responded_by_kind"] not in _OUTSIDE_KINDS:
            continue
        gs = _ts(g["created_at"]).timestamp()
        ge = _ts(g["responded_at"]).timestamp() if g["responded_at"] else t1
        if ge > gs:
            waits.append((max(gs, t0), min(ge, t1)))
    waits = _merge(waits)
    wait_s = _intervals_total(waits)
    model_s = model_ms / 1000
    other_s = max(wall - wait_s - model_s, 0.0)

    energy: dict = {}
    if samples is not None:
        active = []
        cur = t0
        for s, e in waits:
            if s > cur:
                active.append((cur, s))
            cur = max(cur, e)
        if cur < t1:
            active.append((cur, t1))
        for sensor in ("gpu", "cpu"):
            j_act = c_act = j_wait = c_wait = 0.0
            for s, e in active:
                j, c = samples.integrate(s, e, sensor)
                j_act += j
                c_act += c
            for s, e in waits:
                j, c = samples.integrate(s, e, sensor)
                j_wait += j
                c_wait += c
            energy[sensor] = {
                "kwh_active": j_act / 3.6e6, "kwh_waiting": j_wait / 3.6e6,
                "coverage": ((c_act + c_wait) / wall) if wall else 0.0,
            }

    return {
        "spec_id": spec["id"], "title": spec["title"], "status": spec["status"],
        "start": start.isoformat(), "end": end.isoformat(),
        "calls": calls,
        "prompt_tokens": prompt if tokens_known else None,
        "completion_tokens": completion if tokens_known else None,
        "token_coverage": (tokens_known / calls) if calls else None,
        "model_s": model_s if dur_known else None,
        "model_coverage": (dur_known / calls) if calls else None,
        "wall_s": wall, "gate_wait_s": wait_s, "other_s": other_s,
        "by_role": dict(by_role),
        "energy": energy,
        "overlaps": [],
    }


def _mark_overlaps(rows: list[dict]) -> None:
    spans = [(_ts(r["start"]).timestamp(), _ts(r["end"]).timestamp(), r) for r in rows]
    for i, (s1, e1, r1) in enumerate(spans):
        for s2, e2, r2 in spans[i + 1:]:
            if s1 < e2 and s2 < e1:
                r1["overlaps"].append(r2["spec_id"])
                r2["overlaps"].append(r1["spec_id"])


# ── output ───────────────────────────────────────────────────────────────────

def _pct(x: Optional[float]) -> str:
    return "  -" if x is None else f"{100 * x:3.0f}%"


def _num(x, fmt: str) -> str:
    return "n/m" if x is None else format(x, fmt)


def _kwh(e: dict, sensor: str) -> str:
    s = e.get(sensor)
    if not s or s["coverage"] == 0:
        return "n/m"
    return f"{s['kwh_active'] + s['kwh_waiting']:.3f}"


def print_table(rows: list[dict]) -> None:
    hdr = (f"{'spec':14} {'status':10} {'calls':>5} {'prompt tok':>11} {'compl tok':>10} {'tok cov':>7} "
           f"{'model min':>9} {'wall min':>8} {'gate-wait':>9} {'GPU kWh':>8} {'cov':>4} {'CPU kWh':>8} {'cov':>4}")
    print(hdr)
    for r in rows:
        e = r["energy"]
        print(f"{r['spec_id']:14} {r['status'][:10]:10} {r['calls']:5} "
              f"{_num(r['prompt_tokens'], ',d'):>11} {_num(r['completion_tokens'], ',d'):>10} "
              f"{_pct(r['token_coverage']):>7} "
              f"{_num(None if r['model_s'] is None else r['model_s'] / 60, '.1f'):>9} "
              f"{r['wall_s'] / 60:8.1f} {r['gate_wait_s'] / 60:9.1f} "
              f"{_kwh(e, 'gpu'):>8} {_pct(e.get('gpu', {}).get('coverage')):>4} "
              f"{_kwh(e, 'cpu'):>8} {_pct(e.get('cpu', {}).get('coverage')):>4}")


def print_detail(r: dict) -> None:
    print(f"\n{r['spec_id']}  {r['title']}  [{r['status']}]")
    print(f"  window  {r['start']} -> {r['end']}  ({r['wall_s'] / 60:.1f} min)")
    print(f"  wall    model calls {(r['model_s'] or 0) / 60:.1f} min, waiting at gates "
          f"{r['gate_wait_s'] / 60:.1f} min, other (tests, builds, swaps) {r['other_s'] / 60:.1f} min")
    print(f"  calls   {r['calls']}; tokens on {_pct(r['token_coverage']).strip()} of them, "
          f"duration on {_pct(r['model_coverage']).strip()}")
    for role, v in sorted(r["by_role"].items()):
        print(f"    {role:14} {v['calls']:3} calls  {v['prompt_tokens']:>9,} prompt  "
              f"{v['completion_tokens']:>8,} completion  {v['model_s'] / 60:6.1f} min")
    for sensor in ("gpu", "cpu"):
        s = r["energy"].get(sensor)
        if not s:
            print(f"  {sensor.upper()}     n/m (no monitor samples loaded)")
        elif s["coverage"] == 0:
            print(f"  {sensor.upper()}     n/m (no samples in the window)")
        else:
            print(f"  {sensor.upper()}     {s['kwh_active']:.4f} kWh active + {s['kwh_waiting']:.4f} kWh "
                  f"waiting at gates, {100 * s['coverage']:.0f}% of the window sampled")
    if r["overlaps"]:
        print(f"  overlaps in time with {', '.join(r['overlaps'])}: host energy is counted in each")
    print("  not measured: Mac runner time, hosted judges")


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("spec_ids", nargs="*")
    ap.add_argument("--all", action="store_true", help="every spec in the database")
    ap.add_argument("--since", help="specs submitted at or after this ISO date")
    ap.add_argument("--until", help="specs submitted at or before this ISO date")
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--stats", type=Path, default=DEFAULT_STATS,
                    help="the monitor's current CSV; its rotated siblings are read too")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    ids = list(args.spec_ids)
    if args.all or args.since or args.until:
        q, params = "SELECT id FROM specs WHERE 1=1", []
        if args.since:
            q += " AND created_at >= ?"
            params.append(_ts(args.since).isoformat() if "T" in args.since else args.since)
        if args.until:
            q += " AND created_at <= ?"
            params.append(_ts(args.until).isoformat() if "T" in args.until else args.until + "T99")
        ids += [r[0] for r in conn.execute(q + " ORDER BY created_at", params)]
    if not ids:
        ap.error("name a spec, or pass --all / --since / --until")

    samples = Samples.load(args.stats) if args.stats.exists() else None
    rows = [spec_cost(conn, sid, samples) for sid in ids]
    _mark_overlaps(rows)

    if args.json:
        json.dump(rows, sys.stdout, indent=2, default=str)
        print()
        return 0
    if samples is not None and samples.t:
        first = datetime.fromtimestamp(samples.t[0], timezone.utc).isoformat(timespec="seconds")
        print(f"monitor samples: {len(samples.t):,} from {first}"
              + (f" ({samples.unreadable_rows} unreadable rows skipped)" if samples.unreadable_rows else ""))
    else:
        print("monitor samples: none loaded; energy is not measured")
    if len(rows) == 1:
        print_detail(rows[0])
        return 0
    print_table(rows)
    measured = [r for r in rows if r["prompt_tokens"] is not None]
    gpu_rows = [r for r in rows if r["energy"].get("gpu", {}).get("coverage")]
    cpu_rows = [r for r in rows if r["energy"].get("cpu", {}).get("coverage")]
    print(f"\n{len(rows)} specs. Tokens recorded on {len(measured)}: "
          f"{sum(r['prompt_tokens'] for r in measured):,} prompt, "
          f"{sum(r['completion_tokens'] for r in measured):,} completion. "
          f"GPU energy on {len(gpu_rows)}: "
          f"{sum(r['energy']['gpu']['kwh_active'] + r['energy']['gpu']['kwh_waiting'] for r in gpu_rows):.2f} kWh. "
          f"CPU energy on {len(cpu_rows)}: "
          f"{sum(r['energy']['cpu']['kwh_active'] + r['energy']['cpu']['kwh_waiting'] for r in cpu_rows):.2f} kWh.")
    print("Coverage is per spec; an uncovered number is n/m, not zero. Overlapping specs each count "
          "the host's energy in full. Not measured: Mac runner time, hosted judges.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
