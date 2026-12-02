"""Median of repeated isolation runs: research on the scanner loop vs in its own process (synthetic).

    python bench/compare_isolation.py iso_1.json iso_2.json iso_3.json
"""

from __future__ import annotations

import json
import statistics
import sys

KEYS = [("scanner_cycle_ms_idle", "p95"), ("scanner_cycle_ms_with_research", "p50"),
        ("scanner_cycle_ms_with_research", "p95"), ("scanner_cycle_ms_with_research", "p99"),
        ("scanner_cycle_ms_with_research", "max"), ("scanner_cycle_p95_degradation_pct", None),
        ("query_ms_idle", "p95"), ("query_ms_with_research", "p95"), ("query_p95_ratio_to_idle", None),
        ("event_loop_lag_ms_with_research", "p99"), ("event_loop_lag_ms_with_research", "max"),
        ("handover_us", "p95"), ("captures_s", None), ("sm_pass_s", None),
        ("scanner_process_cpu_s_during_research", None), ("captures_written", None), ("scanner_errors", None)]
EXTRA = [("max_backlog", None), ("research_wall_s", None), ("worker", "throughput_captures_per_s"),
         ("worker", "cpu_s"), ("worker", "rss_mb"), ("recovery", "restart_to_drained_s"),
         ("recovery", "recovered_pending"), ("recovery", "exactly_once"), ("publisher", "dropped_backlog"),
         ("publisher", "dropped_local_queue"), ("publisher", "dropped_error")]
IO = ("blks_read", "blks_hit", "tup_inserted", "tup_fetched", "xact_commit")


def med(xs):
    xs = [x for x in xs if x is not None]
    if not xs:
        return None
    if all(isinstance(x, bool) for x in xs):
        return all(xs)
    return round(statistics.median(xs), 2)


def get(r, k, sub):
    v = r.get(k)
    return (v or {}).get(sub) if sub else v


def main() -> None:
    runs = [json.load(open(p, encoding="utf-8")) for p in sys.argv[1:]]
    out = {"synthetic": True, "runs": len(runs), "metrics": {}}
    print(f"{'metric (median of runs)':<52}{'in-process':>14}{'isolated':>14}")
    for k, sub in KEYS:
        name = f"{k}.{sub}" if sub else k
        a = med([get(r.get("inprocess", {}), k, sub) for r in runs])
        b = med([get(r.get("isolated", {}), k, sub) for r in runs])
        out["metrics"][name] = {"inprocess": a, "isolated": b}
        print(f"{name:<52}{str(a):>14}{str(b):>14}")
    for k in IO:
        a = med([((r.get("inprocess", {}).get("db_io_during_research") or {}).get(k)) for r in runs])
        b = med([((r.get("isolated", {}).get("db_io_during_research") or {}).get(k)) for r in runs])
        out["metrics"][f"db_io.{k}"] = {"inprocess": a, "isolated": b}
        print(f"{'db_io.' + k:<52}{str(a):>14}{str(b):>14}")
    for k, sub in EXTRA:
        name = f"{k}.{sub}" if sub else k
        b = med([get(r.get("isolated", {}), k, sub) for r in runs])
        out["metrics"][name] = {"isolated": b}
        print(f"{name:<52}{'':>14}{str(b):>14}")
    print(json.dumps(out))


if __name__ == "__main__":
    main()
