"""Median of repeated contention runs, before vs after (synthetic; see intel_bench.py).

    python bench/compare.py before_1.json before_2.json -- after_1.json after_2.json
"""

from __future__ import annotations

import json
import statistics
import sys

KEYS = [("scanner_cycle_ms_idle", "p95"), ("scanner_cycle_ms_with_intel", "p50"),
        ("scanner_cycle_ms_with_intel", "p95"), ("scanner_cycle_ms_with_intel", "max"),
        ("scanner_cycle_p95_degradation_pct", None), ("event_loop_lag_ms_with_intel", "p99"),
        ("event_loop_lag_ms_with_intel", "max"), ("sm_engine_pass_s", None)]


def load(paths):
    return [json.load(open(p, encoding="utf-8"))["contention"] for p in paths]


def med(runs, k, sub):
    xs = [(r.get(k) or {}).get(sub) if sub else r.get(k) for r in runs]
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs), 2) if xs else None


def main() -> None:
    i = sys.argv.index("--")
    before, after = load(sys.argv[1:i]), load(sys.argv[i + 1:])
    out = {"synthetic": True, "runs": [len(before), len(after)], "metrics": {}}
    print(f"{'metric (median of runs)':<48}{'before':>12}{'after':>12}")
    for k, sub in KEYS:
        name = f"{k}.{sub}" if sub else k
        b, a = med(before, k, sub), med(after, k, sub)
        out["metrics"][name] = {"before": b, "after": a}
        print(f"{name:<48}{str(b):>12}{str(a):>12}")
    print(json.dumps(out))


if __name__ == "__main__":
    main()
