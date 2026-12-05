"""Median of repeated isolation runs: research on the scanner loop vs in its own process (synthetic).

    python bench/compare_isolation.py iso_1.json iso_2.json iso_3.json [--enforce]

Prints the medians and an explicit PASS / FAIL against the Phase 7 engineering targets (unchanged):
  scanner cycle p95 degradation < 5 %, hand-over p95 < 1 ms, ordinary query p95 <= 2x idle, no capture loss,
  bounded backlog, exactly-once after a worker restart.
Synthetic numbers on a shared CI runner: a FAIL is reported, not hidden. --enforce exits 1 on any FAIL.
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
        ("scanner_process_cpu_s_during_research", None), ("captures_written", None), ("scanner_errors", None),
        ("captures_submitted", None)]
EXTRA = [("max_backlog", None), ("research_wall_s", None), ("worker", "throughput_captures_per_s"),
         ("worker", "cpu_s"), ("worker", "rss_mb"), ("recovery", "restart_to_drained_s"),
         ("recovery", "recovered_pending"), ("recovery", "exactly_once"), ("publisher", "dropped_backlog"),
         ("publisher", "dropped_local_queue"), ("publisher", "dropped_error"),
         ("publisher_metrics", "interval_s"), ("publisher_metrics", "written"), ("publisher_metrics", "report_ms_max")]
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
    out["acceptance"] = acceptance(out["metrics"])
    print("\n== acceptance (isolated mode, medians; targets unchanged)")
    for k, v in out["acceptance"].items():
        print(f"{k:<52}{v['value']!s:>14}  target {v['target']:<10} {'PASS' if v['pass'] else 'FAIL'}")
    out["profiles"] = profiles(runs)
    print(json.dumps(out))
    if "--enforce" in sys.argv and not all(v["pass"] for v in out["acceptance"].values()):
        sys.exit(1)


PROFILE_KEYS = [("scanner_cycle_p95_degradation_pct", None), ("scanner_cycle_ms_with_research", "p95"),
                ("scanner_cycle_ms_with_research", "p99"), ("query_p95_ratio_to_idle", None),
                ("event_loop_lag_ms_with_research", "p99"), ("handover_us", "p95"), ("max_backlog", None),
                ("research_wall_s", None), ("sm_pass_s", None), ("worker", "throughput_captures_per_s"),
                ("worker", "cpu_s"), ("worker", "rss_mb"), ("captures_written", None), ("captures_submitted", None),
                ("scanner_errors", None), ("publisher", "dropped_backlog"), ("publisher", "dropped_local_queue"),
                ("publisher", "dropped_error")]


def profiles(runs: list[dict]) -> dict:
    """Per resource profile: median and range (variability across runs) of each metric, and the acceptance."""
    names = []
    for r in runs:
        for n in (r.get("profiles") or {}):
            if n not in names:
                names.append(n)
    if not names:
        return {}
    res = {}
    print("\n== resource profiles (isolated worker, identical workload; median [min-max] of runs)")
    print(f"{'metric':<44}" + "".join(f"{n:>26}" for n in names))
    for k, sub in PROFILE_KEYS:
        name = f"{k}.{sub}" if sub else k
        row = f"{name:<44}"
        for n in names:
            xs = [get((r.get("profiles") or {}).get(n) or {}, k, sub) for r in runs]
            xs = [x for x in xs if isinstance(x, (int, float)) and not isinstance(x, bool)]
            m = med(xs)
            res.setdefault(n, {"metrics": {}})["metrics"][name] = {"isolated": m, "min": min(xs) if xs else None,
                                                                   "max": max(xs) if xs else None, "n": len(xs)}
            row += f"{(f'{m} [{min(xs)}-{max(xs)}]' if xs else 'None'):>26}"
        print(row)
    for n in names:
        res[n]["acceptance"] = acceptance(res[n]["metrics"])
        res[n]["recovery_tested"] = False
        bud = [((r.get("profiles") or {}).get(n) or {}).get("worker", {}).get("cpu_budget") for r in runs]
        res[n]["cpu_budget"] = next((b for b in bud if b), None)
        fails = [k for k, v in res[n]["acceptance"].items() if not v["pass"] and k != "recovery_exactly_once"]
        print(f"acceptance {n:<12} " + ("PASS" if not fails else "FAIL: " + ", ".join(fails))
              + " (recovery is tested once, on the first profile)")
    return res


def acceptance(m: dict) -> dict:
    iso = {k: (v or {}).get("isolated") for k, v in m.items()}
    wrote, sent = iso.get("captures_written"), iso.get("captures_submitted")

    def chk(value, ok, target):
        return {"value": value, "target": target, "pass": bool(value is not None and ok(value))}

    return {
        "scanner_cycle_p95_degradation_pct": chk(iso.get("scanner_cycle_p95_degradation_pct"), lambda v: v < 5, "< 5 %"),
        "handover_us.p95": chk(iso.get("handover_us.p95"), lambda v: v < 1000, "< 1000 us"),
        "query_p95_ratio_to_idle": chk(iso.get("query_p95_ratio_to_idle"), lambda v: v <= 2.0, "<= 2.0x"),
        "capture_loss": chk(None if wrote is None or sent is None else sent - wrote, lambda v: v == 0, "0"),
        # bounded backlog: the stream never holds more than the whole synthetic workload (no runaway growth)
        "max_backlog": chk(iso.get("max_backlog"), lambda v: sent is not None and v <= sent, "<= submitted"),
        "scanner_errors": chk(iso.get("scanner_errors"), lambda v: v == 0, "0"),
        "publisher_drops": chk(sum(x or 0 for x in (iso.get("publisher.dropped_backlog"),
                                                    iso.get("publisher.dropped_local_queue"),
                                                    iso.get("publisher.dropped_error"))), lambda v: v == 0, "0"),
        "recovery_exactly_once": chk(iso.get("recovery.exactly_once"), lambda v: v is True, "true"),
    }


if __name__ == "__main__":
    main()
