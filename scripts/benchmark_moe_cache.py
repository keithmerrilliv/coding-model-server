#!/usr/bin/env python3
"""DEV-979 item 1: does llama-server's expert cache speed up the CPU-expert rungs?

    ./venv/bin/python scripts/benchmark_moe_cache.py \
        [--agents deep_implementer deep_reviewer moe_implementer] \
        [--sizes 0 1024 2048 3072 4096] [--floor-mib 800]

`--moe-cache-mib N` keeps a GPU cache of the expert weights that `cpu_moe`
leaves in host RAM. The roster passes it nowhere. For each agent this spawns
the production build (`tools/`) on the scratch port with the exact production
argv plus `--moe-cache-mib N`, for each N in --sizes, and measures resident
VRAM, the free VRAM the admission check would see, and prefill and decode
tok/s on the short and long prompts (the same measurement as
benchmark_roster_builds.py, which this reuses).

A size is skipped once a smaller one failed to load or left less than
--floor-mib free: the admission check needs its margin, and a cache that
leaves none would only move the failure to the next swap. N = 0 is the
baseline. The card must be free; the script refuses while VRAM use is above
--max-used-mib and never touches the live server's child.

Prints one JSON line per (agent, size) and a table at the end.
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _llama_bench import TOOLS, gpu_used  # noqa: E402
from benchmark_roster_builds import (  # noqa: E402
    LONG_CHARS, LONG_SOURCE, distinct_models, measure,
)

DEFAULT_AGENTS = ["deep_implementer", "deep_reviewer", "moe_implementer"]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--agents", nargs="*", default=DEFAULT_AGENTS)
    ap.add_argument("--sizes", nargs="*", type=int, default=[0, 1024, 2048, 3072, 4096])
    ap.add_argument("--floor-mib", type=int, default=800,
                    help="stop growing the cache once free VRAM falls below this")
    ap.add_argument("--n-predict", type=int, default=256)
    ap.add_argument("--max-used-mib", type=int, default=2000,
                    help="refuse to spawn while the card holds more than this")
    ap.add_argument("--out", type=Path, default=Path("/tmp/benchmark_moe_cache.jsonl"))
    args = ap.parse_args()

    binary, libdir = os.path.join(TOOLS, "llama-server"), TOOLS
    long_prompt = (LONG_SOURCE.read_text()[:LONG_CHARS]
                   + "\n\nSummarise what this module does in five sentences.")
    rows = []
    for _key, (names, cfg) in distinct_models(args.agents).items():
        for size in sorted(args.sizes):
            if gpu_used() > args.max_used_mib:
                print(f"refusing: the card holds {gpu_used()} MiB "
                      f"(> {args.max_used_mib}); unload the live model first",
                      file=sys.stderr)
                return 2
            tag = f"{names[0]}-moecache{size}"
            print(f"[{time.strftime('%H:%M:%S')}] {'/'.join(names)} "
                  f"--moe-cache-mib {size} ...", flush=True)
            extra = ["--moe-cache-mib", str(size)] if size else []
            res = measure(binary, libdir, cfg, long_prompt, tag, args.n_predict,
                          args.max_used_mib, extra_args=extra)
            row = {"agents": names, "moe_cache_mib": size, **res}
            rows.append(row)
            with args.out.open("a") as f:
                f.write(json.dumps({k: v for k, v in row.items()
                                    if k != "short_output"}) + "\n")
            if "error" in res or res.get("free_mib", 0) < args.floor_mib:
                print(f"  stopping {names[0]} at {size} MiB: "
                      f"{res.get('error') or str(res.get('free_mib')) + ' MiB free'}",
                      flush=True)
                break

    print(f"\n{'agents':<34} {'cache':>6} {'VRAM':>6} {'free':>6} "
          f"{'pp short':>9} {'tg short':>9} {'pp long':>8} {'tg long':>8}")
    for r in rows:
        name = "/".join(r["agents"])
        if "error" in r:
            print(f"{name:<34} {r['moe_cache_mib']:>6} ERROR {r['error']}")
            continue
        s, lg = r["short"], r["long"]
        print(f"{name:<34} {r['moe_cache_mib']:>6} {r['vram_mib']:>6} {r['free_mib']:>6} "
              f"{s['prefill_tps'] or 0:>9.1f} {s['decode_tps'] or 0:>9.2f} "
              f"{lg['prefill_tps'] or 0:>8.1f} {lg['decode_tps'] or 0:>8.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
