#!/usr/bin/env python3
"""DEV-1059: a paired comparison of two agents on the golden set.

``scripts/eval_report.py`` gives each agent its own pass rate with its own
interval; that throws away the fact that both agents ran the same cases, and
cases differ far more than agents do. This script looks at the difference on
each case instead: the challenger's pass rate on a case minus the incumbent's,
over the cases both agents have a scored run for.

    venv/bin/python scripts/eval_paired.py var/eval_runs/golden_v1.jsonl \
        --challenger challenger-a --incumbent incumbent-b [--margin 10]

It calculates and prints; it decides nothing. The roster's margin is 10 points
at 5 runs a case (``eval/DECISION_RULE.md``, which a person applies reading that
report and this one). It is not the default here, so that a report says which
margin it was read with only when somebody asked for one.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from eval_report import EMPTY_AGENT, latest  # noqa: E402


def case_rates(rows: list[dict], agent: str) -> dict[str, tuple[int, int]]:
    """Passes and scored runs per case for one agent, ``{case: (passed, n)}``.

    A later row for the same agent, case and run supersedes the earlier one
    (``latest``), and a row that is not ``scored`` is never counted. A case
    with no scored run does not appear.
    """
    out: dict[str, tuple[int, int]] = {}
    passed: dict[str, int] = {}
    total: dict[str, int] = {}
    for r in latest(rows):
        if r.get("agent") != agent or r.get("status") != "scored":
            continue
        case = r["case"]
        passed[case] = passed.get(case, 0) + (1 if r.get("result") == "pass" else 0)
        total[case] = total.get(case, 0) + 1
    for case in sorted(total):
        out[case] = (passed.get(case, 0), total[case])
    return out


def sign_test(wins: int, losses: int) -> float:
    """Exact two-sided sign test p-value; ties are left out, as it does."""
    n = wins + losses
    if n == 0:
        return 1.0
    k = min(wins, losses)
    return min(1.0, 2 * sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n)


def bootstrap_interval(differences: list[float], *, draws: int = 10_000,
                       seed: int = 1059) -> tuple[float, float]:
    """A 95 % percentile interval for the mean difference, resampling cases.

    The draws come from a private ``random.Random(seed)``, so a report reads
    the same every time.
    """
    if not differences:
        raise ValueError("bootstrap_interval needs at least one difference")
    rng = random.Random(seed)
    n = len(differences)
    means = sorted(
        sum(differences[rng.randrange(n)] for _ in range(n)) / n for _ in range(draws)
    )
    return means[int(0.025 * draws)], means[int(0.975 * draws) - 1]


def paired(rows: list[dict], challenger: str, incumbent: str) -> dict:
    """The case-by-case difference between two agents on common cases."""
    ch = case_rates(rows, challenger)
    inc = case_rates(rows, incumbent)
    cases = sorted(set(ch) & set(inc))
    differences = [ch[c][0] / ch[c][1] - inc[c][0] / inc[c][1] for c in cases]
    wins = sum(1 for d in differences if d > 0)
    losses = sum(1 for d in differences if d < 0)
    ties = sum(1 for d in differences if d == 0)
    if not cases:
        mean: float | None = None
        interval: tuple[float, float] | None = None
        p = 1.0
    else:
        mean = sum(differences) / len(differences)
        interval = bootstrap_interval(differences)
        p = sign_test(wins, losses)
    return {
        "cases": cases,
        "differences": differences,
        "mean_difference": mean,
        "wins": wins,
        "losses": losses,
        "ties": ties,
        "sign_p": p,
        "interval": interval,
        "only_challenger": len(set(ch) - set(inc)),
        "only_incumbent": len(set(inc) - set(ch)),
    }


def noise(rows: list[dict], agent: str) -> float | None:
    """How far apart two runs of one agent are expected to be by chance: the
    standard deviation of the mean paired difference of an agent with itself.

    ``None`` when the agent has no case with a scored run.
    """
    rates = case_rates(rows, agent)
    if not rates:
        return None
    terms = []
    for passed, n in rates.values():
        p = passed / n
        terms.append(2 * p * (1 - p) / n)
    return math.sqrt(sum(terms)) / len(rates)


def verdict(result: dict, margin: float | None) -> str:
    """What the interval alone says, with an optional tolerated shortfall."""
    interval = result.get("interval")
    if interval is None:
        return "no common cases"
    low, high = interval[0], interval[1]
    if low > 0:
        return "better"
    if high < 0:
        return "worse"
    if margin is not None and low >= -margin:
        return "not worse than the margin"
    return "could not tell"


def report(rows: list[dict], challenger: str, incumbent: str,
           margin: float | None = None) -> str:
    """The plain-text report. Eight lines, in order, some left out."""
    res = paired(rows, challenger, incumbent)
    lines = [f"{challenger} against {incumbent}, {len(res['cases'])} common cases"]
    if res["mean_difference"] is not None and res["interval"] is not None:
        low, high = res["interval"]
        lines.append(f"Mean difference: {100 * res['mean_difference']:+.1f} points "
                     f"(95 % interval {100 * low:+.1f} to {100 * high:+.1f})")
    lines.append(f"Cases won {res['wins']}, lost {res['losses']}, tied {res['ties']}; "
                 f"sign test p = {res['sign_p']:.3f}")
    nz = noise(rows, incumbent)
    if nz is not None:
        lines.append(f"Chance alone: two runs of {incumbent} differ by about "
                     f"{100 * nz:.1f} points (one standard deviation)")
    if res["only_challenger"] or res["only_incumbent"]:
        lines.append(f"Left out: {res['only_challenger']} cases only {challenger} has, "
                     f"{res['only_incumbent']} only {incumbent} has")
    lines.append("Margin: none given" if margin is None
                 else f"Margin: {100 * margin:.1f} points")
    lines.append(f"Reading: {verdict(res, margin)}")
    lines.append("This is one input to the decision rule, not a decision.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("file", type=Path)
    ap.add_argument("--challenger", required=True)
    ap.add_argument("--incumbent", required=True)
    ap.add_argument("--margin", type=float, default=None,
                    help="points the challenger may be worse by (5 means a rate of 0.05)")
    args = ap.parse_args(argv)
    if args.margin is not None and args.margin < 0:
        ap.error("--margin must not be negative")
    if args.challenger == args.incumbent:
        ap.error("the challenger and the incumbent must not be the same agent")
    for name, agent in (("--challenger", args.challenger), ("--incumbent", args.incumbent)):
        if agent == EMPTY_AGENT:
            ap.error(f"{name} must not be {EMPTY_AGENT}")
    rows = [json.loads(line) for line in args.file.read_text().splitlines() if line.strip()]
    agents = {r.get("agent") for r in rows}
    for name, agent in (("--challenger", args.challenger), ("--incumbent", args.incumbent)):
        if agent not in agents:
            ap.error(f"{name} {agent} has no row in {args.file}")
    margin = None if args.margin is None else args.margin / 100    # points to a rate
    print(report(rows, args.challenger, args.incumbent, margin))
    return 0


if __name__ == "__main__":
    sys.exit(main())
