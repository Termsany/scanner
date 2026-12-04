"""Acceptance gates over repeated single-VPS benchmark runs (bench/single_vps_bench.py). Synthetic; never one run.

    python bench/compare_single_vps.py svps_1.json svps_2.json ... [--enforce-safety] [--enforce] [--json out.json]

Targets (unchanged, SINGLE_VPS_PERFORMANCE_REPORT.md):
  performance  scanner cycle p95 degradation <= 5 % (median over runs of the pooled per-run figure; the per-block
               median and a bootstrap 90 % interval over all blocks are printed too), hand-over p95 < 1 ms,
               ordinary query p95 <= 2x idle (median of per-block ratios)
  safety       no silent loss (submitted = written + counted drops, every run), bounded backlog (<= 400 messages),
               the worker never crashed or was killed (exit 0, every run), worker RSS under its 576 MB limit,
               no scanner error
--enforce-safety exits 1 when a safety gate fails; --enforce also when a performance gate fails. A FAIL is
printed either way: nothing is hidden.
"""

from __future__ import annotations

import json
import random
import statistics
import sys

WORKER_MEM_MB = 576
MAX_BACKLOG = 400


def med(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs), 3) if xs else None


def boot_ci(xs, q=(0.05, 0.95), n=2000, seed=7):
    xs = [x for x in xs if x is not None]
    if len(xs) < 3:
        return None
    rng = random.Random(seed)
    meds = sorted(statistics.median(rng.choices(xs, k=len(xs))) for _ in range(n))
    return [round(meds[int(q[0] * n)], 2), round(meds[int(q[1] * n) - 1], 2)]


def evaluate(runs: list[dict]) -> dict:
    pooled = [r.get("scanner_cycle_p95_degradation_pct_pooled") for r in runs]
    block_med = [r.get("scanner_cycle_p95_degradation_pct_block_median") for r in runs]
    all_blocks = [b.get("degradation_pct") for r in runs for b in r.get("blocks") or []]
    hand = [(r.get("handover_us") or {}).get("p95") for r in runs]
    qratio = [r.get("query_p95_ratio_block_median") for r in runs]
    out = {
        "runs": len(runs), "profile": sorted({r.get("profile") for r in runs}),
        "degradation_pct_pooled_median": med(pooled), "degradation_pct_pooled_runs": pooled,
        "degradation_pct_block_median_median": med(block_med),
        "degradation_pct_all_blocks_median": med(all_blocks), "degradation_pct_all_blocks_ci90": boot_ci(all_blocks),
        "scanner_p95_idle_ms_median": med([(r.get("scanner_cycle_ms_idle") or {}).get("p95") for r in runs]),
        "scanner_p95_busy_ms_median": med([(r.get("scanner_cycle_ms_with_research") or {}).get("p95") for r in runs]),
        "scanner_p99_busy_ms_median": med([(r.get("scanner_cycle_ms_with_research") or {}).get("p99") for r in runs]),
        "loop_lag_p99_ms_median": med([(r.get("event_loop_lag_ms_with_research") or {}).get("p99") for r in runs]),
        "handover_p95_us_median": med(hand), "query_p95_ratio_median": med(qratio),
        "captures_submitted": [r.get("captures_submitted") for r in runs],
        "captures_written": [r.get("captures_written") for r in runs],
        "producer_drops": [r.get("producer_drops") for r in runs],
        "unaccounted": [r.get("unaccounted") for r in runs],
        "max_backlog": [r.get("max_backlog") for r in runs],
        "worker_exit_codes": [r.get("worker_exit_code") for r in runs],
        "worker_rss_mb": [(r.get("worker") or {}).get("rss_mb") for r in runs],
        "worker_cpu_s": [(r.get("worker") or {}).get("cpu_s") for r in runs],
        "cpu_budget_throttles": [((r.get("worker") or {}).get("cpu_budget") or {}).get("throttles") for r in runs],
        "scanner_errors": [r.get("scanner_errors") for r in runs],
    }
    d = out["degradation_pct_pooled_median"]
    perf = {
        "scanner_p95_degradation_le_5pct": d is not None and d <= 5.0,
        "handover_p95_lt_1ms": out["handover_p95_us_median"] is not None and out["handover_p95_us_median"] < 1000,
        "query_p95_le_2x": out["query_p95_ratio_median"] is not None and out["query_p95_ratio_median"] <= 2.0,
    }
    safety = {
        "no_silent_loss": all(u == 0 for u in out["unaccounted"]) and len(runs) > 0,
        "bounded_backlog": all(b is not None and b <= MAX_BACKLOG for b in out["max_backlog"]),
        "worker_no_crash_or_kill": all(c == 0 for c in out["worker_exit_codes"]),
        "worker_rss_under_limit": all(m is not None and m < WORKER_MEM_MB for m in out["worker_rss_mb"]),
        "no_scanner_errors": all(e == 0 for e in out["scanner_errors"]),
        "repeated_runs": len(runs) >= 3,
    }
    out["performance_gates"] = perf
    out["safety_gates"] = safety
    return out


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    jout = None
    if "--json" in sys.argv:
        jout = sys.argv[sys.argv.index("--json") + 1]
        args = [a for a in args if a != jout]
    runs = [json.load(open(p, encoding="utf-8")) for p in args]
    r = evaluate(runs)
    for k, v in r.items():
        if k not in ("performance_gates", "safety_gates"):
            print(f"{k:<44}{v}")
    print()
    for group in ("performance_gates", "safety_gates"):
        for k, ok in r[group].items():
            print(f"{'PASS' if ok else 'FAIL'}  {group[:-6]}: {k}")
    if jout:
        with open(jout, "w", encoding="utf-8") as f:
            json.dump(r, f, indent=1)
    if "--enforce" in sys.argv and not all({**r["performance_gates"], **r["safety_gates"]}.values()):
        return 1
    if "--enforce-safety" in sys.argv and not all(r["safety_gates"].values()):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
