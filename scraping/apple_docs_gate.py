#!/usr/bin/env python3
"""Sanity gate and baseline stamp for refresh_apple_docs.sh.

    apple_docs_gate.py gate  <work> <stamp> <min_ratio> <crawl_rc>
    apple_docs_gate.py stamp <stamp> <gate_json> [framework ...]

`gate` prints a JSON verdict for one harvest; `stamp` folds the frameworks
that were actually published into the baseline the next run is compared to.

The baseline is per framework and only ever moves for a framework that passed
the gate and was published. A collapsed framework that became the baseline
would make the next collapse look normal, and a filtered run that rewrote the
whole stamp would leave every other framework with no baseline at all, which
disarms the ratio check for them.
"""
import json
import sys
import time
from pathlib import Path


def harvest_counts(work: Path) -> dict:
    counts = {}
    for f in sorted(work.glob("*.jsonl")):
        with f.open() as fh:
            counts[f.stem] = sum(1 for _ in fh)
    return counts


def load_baseline(stamp_path: Path) -> dict:
    if not stamp_path.exists():
        return {}
    return json.loads(stamp_path.read_text()).get("counts", {})


def evaluate(work: Path, stamp_path: Path, min_ratio: float, crawl_rc: int) -> dict:
    counts = harvest_counts(work)
    prev = load_baseline(stamp_path)
    ok, skip = [], []
    for fw, n in counts.items():
        p = prev.get(fw)
        if p and n < p * min_ratio:
            skip.append(f"{fw}({n} vs {p})")
        elif n == 0:
            skip.append(f"{fw}(empty)")
        else:
            ok.append(fw)
    reasons = []
    # The crawler exits non-zero when fetches failed; its pages are then an
    # unknown subset of the framework, and replace-not-append would publish
    # that subset over the good copy.
    if crawl_rc != 0:
        reasons.append(f"crawl exited {crawl_rc}")
    if not counts:
        reasons.append("no harvest files")
    elif not ok:
        reasons.append("no framework passed")
    if prev and len(skip) > len(ok):
        reasons.append("most frameworks collapsed vs the last run")
    return {"verdict": "ABORT" if reasons else "OK", "reasons": reasons,
            "publish": [] if reasons else ok, "skip": skip, "counts": counts}


def update_stamp(stamp_path: Path, gate: dict, published: list) -> dict:
    stamp = json.loads(stamp_path.read_text()) if stamp_path.exists() else {}
    counts = dict(stamp.get("counts", {}))
    for fw in published:
        counts[fw] = gate["counts"][fw]
    stamp.update({"counts": counts, "published": list(published),
                  "skip": gate.get("skip", []),
                  "published_at": time.strftime("%F %T")})
    stamp_path.write_text(json.dumps(stamp, indent=2))
    return stamp


def main(argv: list) -> int:
    if argv[:1] == ["gate"] and len(argv) == 5:
        print(json.dumps(evaluate(Path(argv[1]), Path(argv[2]),
                                  float(argv[3]), int(argv[4]))))
        return 0
    if argv[:1] == ["stamp"] and len(argv) >= 3:
        update_stamp(Path(argv[1]), json.loads(argv[2]), argv[3:])
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
