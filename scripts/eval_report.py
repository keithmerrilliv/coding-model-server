#!/usr/bin/env python3
"""DEV-978: the golden-set report: pass rate with a 95 % interval, failure
classes, and median cost per case, per agent.

    venv/bin/python scripts/eval_report.py [FILE] [--markdown]

Reads the JSONL rows ``eval_repeat.py`` writes. Only ``scored`` rows count
toward a pass rate; ``unreproducible`` replays are reported beside it, never
as failures. A later row for the same agent, case and run supersedes an
earlier one. "On common cases" is the pass rate on the cases every agent in
the file could attempt, and a replay answered on a larger-window tier
(DEV-1036) is listed under the agent it was run for. The interval is Wilson's score interval, which stays inside
[0, 1] and behaves at small n and at rates near 0 or 1.

Controls, both printed:

* negative: agent ``__empty__`` must score 0;
* positive: on the done-spec cases, how often an incumbent's replay agrees
  with the archived outcome of that same first attempt (approved = pass).

The decision rule (``eval/DECISION_RULE.md``) is applied by a person reading
this report; the report gives the numbers the rule names.
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT = REPO / "var" / "eval_runs" / "golden_v1.jsonl"
EMPTY_AGENT = "__empty__"


def wilson(passed: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95 % Wilson score interval for passed/n; (0, 0) when n is 0."""
    if n == 0:
        return 0.0, 0.0
    p = passed / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def _median(xs: list) -> float | None:
    xs = [x for x in xs if isinstance(x, (int, float))]
    return round(statistics.median(xs), 1) if xs else None


def latest(rows: list[dict]) -> list[dict]:
    """One row per (agent, case, run): the last written. A replay that is run
    again (DEV-1036: a case a larger window can now hold) supersedes the
    earlier row instead of being counted beside it."""
    kept: dict[tuple, dict] = {}
    for i, r in enumerate(rows):
        kept[(r["agent"], r["case"], r.get("run", ("row", i)))] = r
    return list(kept.values())


def common_cases(rows: list[dict]) -> set[str]:
    """The cases every agent in the file has a scored row for, so pass rates
    can be compared on one footing whatever each agent's window."""
    per_agent: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        if r["agent"] != EMPTY_AGENT and r.get("status") == "scored":
            per_agent[r["agent"]].add(r["case"])
    return set.intersection(*per_agent.values()) if per_agent else set()


def failure_of(row: dict) -> str:
    """A failed row's class. Rows written before ``missing_output`` existed
    recorded that event as ``parse_failure``; they are read as what they
    were, so a report over old and new rows counts one thing one way."""
    cls = row.get("failure") or "?"
    if cls == "parse_failure" and "planned implement output(s) not produced" in (
            row.get("failure_detail") or ""):
        return "missing_output"
    return cls


def missing_sub_causes(row: dict) -> list[str]:
    """Per missing file, whether it was in an earlier attempt and not
    re-emitted, or has never existed. An older row did not record it: a first
    attempt (``:r0``) can only be ``never_emitted``, a retry is ``unrecorded``."""
    if failure_of(row) != "missing_output":
        return []
    sub = row.get("failure_sub")
    if isinstance(sub, dict) and sub:
        return [str(v) for v in sub.values()]
    return ["never_emitted" if str(row.get("case", "")).endswith(":r0") else "unrecorded"]


def summarise(rows: list[dict]) -> dict:
    rows = latest(rows)
    common = common_cases(rows)
    by_agent: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_agent[r["agent"]].append(r)
    out = {}
    for agent, rs in sorted(by_agent.items()):
        scored = [r for r in rs if r.get("status") == "scored"]
        passed = sum(1 for r in scored if r.get("result") == "pass")
        lo, hi = wilson(passed, len(scored))
        on_common = [r for r in scored if r["case"] in common]
        common_passed = sum(1 for r in on_common if r.get("result") == "pass")
        by_tier: dict[str, dict] = {}
        for r in scored:
            if r.get("tier"):
                t = by_tier.setdefault(r["tier"], {"n": 0, "passed": 0, "model_s": []})
                t["n"] += 1
                t["passed"] += r.get("result") == "pass"
                t["model_s"].append(r.get("model_s"))
        for t in by_tier.values():
            t["median_model_s"] = _median(t.pop("model_s"))
        per_kind = {}
        for kind in sorted({r.get("kind") for r in scored}):
            k = [r for r in scored if r.get("kind") == kind]
            kp = sum(1 for r in k if r.get("result") == "pass")
            per_kind[kind] = {"n": len(k), "passed": kp, "rate": round(kp / len(k), 3) if k else None,
                              "interval": [round(x, 3) for x in wilson(kp, len(k))]}
        # The control compares a replay with a gate's verdict on the archived
        # attempt. An archived attempt that reached no gate has no verdict to
        # agree with, so its case is left out (Keith, 2026-12-10).
        done_all = [r for r in scored if r.get("kind") == "done_first"]
        done = [r for r in done_all
                if (r.get("archived") or {}).get("outcome") != "no_gate"]
        agree = sum(1 for r in done
                    if (r.get("result") == "pass") == ((r.get("archived") or {}).get("outcome") == "approved"))
        out[agent] = {
            "scored": len(scored), "passed": passed,
            "rate": round(passed / len(scored), 3) if scored else None,
            "interval": [round(lo, 3), round(hi, 3)],
            "unreproducible": sum(1 for r in rs if r.get("status") == "unreproducible"),
            "ineligible": sum(1 for r in rs if r.get("status") == "ineligible"),
            "cases": len({r["case"] for r in rs}),
            "failures": dict(Counter(failure_of(r) for r in scored
                                     if r.get("result") != "pass").most_common()),
            "missing_output": dict(Counter(
                c for r in scored if r.get("result") != "pass"
                for c in missing_sub_causes(r)).most_common()),
            "assists": _assists(scored),
            "median_model_s": _median([r.get("model_s") for r in scored]),
            "median_wall_s": _median([r.get("wall_s") for r in scored]),
            "median_tokens": _median([r.get("tokens") for r in scored]),
            "by_kind": per_kind,
            "positive_control": {"done_cases": len(done), "agree_with_archive": agree,
                                 "no_gate_excluded": len(done_all) - len(done)},
            "common": {"cases": len(common), "n": len(on_common), "passed": common_passed,
                       "rate": round(common_passed / len(on_common), 3) if on_common else None},
            "by_tier": by_tier,
        }
    return out


def _assists(scored: list[dict]) -> dict:
    """How many scored replays the daemon completed, and how many of those
    passed: a cited file carried forward, a left-out file supplied by a
    follow-up call, a file asked for whole after its edit blocks missed."""
    out: dict = {}
    for r in scored:
        a = r.get("assists") or {}
        used = []
        if a.get("carried_cited"):
            used.append("carried_cited")
        if (a.get("follow_up") or {}).get("supplied"):
            used.append("follow_up")
        if (a.get("edit_fallback") or {}).get("supplied"):
            used.append("edit_fallback")
        for name in used:
            slot = out.setdefault(name, {"n": 0, "passed": 0})
            slot["n"] += 1
            slot["passed"] += r.get("result") == "pass"
    return out


def markdown(summary: dict) -> str:
    lines = ["| Agent | Pass rate (95 % CI) | Scored | On common cases | Unrepro. | Ineligible | "
             "Near miss | Done spec | Median model min | Median tokens | Top failures |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for agent, s in summary.items():
        def kind(k):
            v = s["by_kind"].get(k)
            return f"{v['passed']}/{v['n']}" if v else "–"
        rate = "–" if s["rate"] is None else f"{s['rate']:.0%} ({s['interval'][0]:.0%}–{s['interval'][1]:.0%})"
        model_min = "–" if s["median_model_s"] is None else f"{s['median_model_s'] / 60:.1f}"
        fails = ", ".join(f"{k} {v}" for k, v in list(s["failures"].items())[:3]) or "–"
        c = s["common"]
        on_common = "–" if c["rate"] is None else f"{c['rate']:.0%} ({c['passed']}/{c['n']})"
        lines.append(f"| `{agent}` | {rate} | {s['scored']} | {on_common} | {s['unreproducible']} | "
                     f"{s['ineligible']} | "
                     f"{kind('near_miss')} | {kind('done_first')} | {model_min} | "
                     f"{s['median_tokens'] or '–'} | {fails} |")
    empty = summary.get(EMPTY_AGENT)
    lines.append("")
    n_common = max((s["common"]["cases"] for s in summary.values()), default=0)
    lines.append(f"Common cases: the {n_common} every agent has a scored replay for.")
    for agent, s in summary.items():
        for tier, t in sorted(s["by_tier"].items()):
            model_min = "–" if t["median_model_s"] is None else f"{t['median_model_s'] / 60:.1f}"
            lines.append(f"Window tier (`{agent}` on `{tier}`): {t['passed']}/{t['n']} passed, "
                         f"median {model_min} model min")
    for agent, s in summary.items():
        if s["missing_output"]:
            lines.append(f"Missing output (`{agent}`), per file: "
                         + ", ".join(f"{k} {v}" for k, v in s["missing_output"].items()))
    for agent, s in summary.items():
        if s["assists"]:
            lines.append(f"Completed by the daemon (`{agent}`): " + ", ".join(
                f"{k} {v['n']} ({v['passed']} passed)" for k, v in s["assists"].items()))
    lines.append(f"Negative control (`{EMPTY_AGENT}`): "
                 + ("not run" if empty is None else
                    f"{empty['passed']}/{empty['scored']} passed "
                    + ("✓ (must be 0)" if empty["passed"] == 0 else "✗ MUST BE 0")))
    for agent, s in summary.items():
        pc = s["positive_control"]
        if agent != EMPTY_AGENT and pc["done_cases"]:
            lines.append(f"Positive control (`{agent}`): replay agrees with the archived first-attempt "
                         f"outcome on {pc['agree_with_archive']}/{pc['done_cases']} done-spec runs"
                         + (f" ({pc['no_gate_excluded']} more left out: the archived attempt "
                            f"reached no gate)" if pc.get("no_gate_excluded") else ""))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("file", nargs="?", type=Path, default=DEFAULT)
    ap.add_argument("--markdown", action="store_true")
    args = ap.parse_args(argv)
    rows = [json.loads(line) for line in args.file.read_text().splitlines() if line.strip()]
    summary = summarise(rows)
    print(markdown(summary) if args.markdown else json.dumps(summary, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
