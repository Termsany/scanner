# Stage A and Stage B: performance measurements and acceptance gates

These measurements run on the **research host** (RESEARCH_VPS_PLAN.md), in the `alpha-staging` project only.

- **Gates:** the Phase 7 gates in STAGING_CHECKLIST.md §2, **unchanged**.
- **Stage A:** gives the baseline.
- **Stage B:** compares against it, one research flag at a time.

## What is measured, and how

| Metric | Source | Command / place |
|---|---|---|
| Scanner cycle time p50 / p95 / p99, failed cycles | staging `scanner_runs` table | the SQL at the end of `deploy/staging/stage_a_baseline.sh` |
| CPU, memory, block IO per container (every minute) | `docker stats` | `stage_a_baseline.sh` |
| Host load, CPU / IO PSI, **steal** | `/proc/loadavg`, `/proc/pressure/*`, `vmstat 5` | `stage_a_baseline.sh`; add `vmstat 60 >> vmstat.txt` alongside |
| Restarts and health | `docker inspect` | end of `stage_a_baseline.sh` |
| API query latency p95 | probe from the host | the loop below |
| Event-loop freezes (worker) | `loop watch:` log line every 10 min | `docker compose -p alpha-staging logs worker \| grep "loop watch"` |
| Hand-over p95 and `publisher.dropped_*` (Stage B) | `app/intel/bus.py::Publisher` (`stats`, `handover_us`) | **not exposed in the running app yet**: see "Gap" |
| intel-worker resource use and throttles (Stage B) | the worker heartbeat (`health_gates`), `research_throttled` rows | `logs intel-worker \| grep -E "resources\|throttl\|health"` |
| Storage growth (Stage B) | `pg_total_relation_size` of the intel tables | `psql` on **staging**, once a day |

**API probe** (on the research host, through the staging API on loopback, 1 request per second):

```bash
for i in $(seq 3600); do
  curl -s -o /dev/null -w '%{time_total}\n' http://127.0.0.1:18000/api/tokens
  sleep 1
done > api_lat.txt
sort -n api_lat.txt | awk '{a[NR]=$1} END {print "p50",a[int(NR*.5)],"p95",a[int(NR*.95)],"p99",a[int(NR*.99)]}'
```

## Stage A: baseline (approval 7)

- **Setup:** every `INTEL_*_ENABLED=false` (preflight `--stage A`), `LIVE_MODE=off`.
- **Run:** 15 minutes of warm-up, then **60 minutes** of steady state, with the API probe running at the same
  time. **Two runs, at different hours.**
- **Report:** the median of the runs and their spread, for each metric in the table above.
- **A run is valid only if:**
  - the preflight passed;
  - every flag was off;
  - 0 restarts;
  - failed cycles stayed under 5 %;
  - no provider was blocked for more than 5 minutes;
  - average steal stayed under 5 %. Otherwise note it, and repeat on a quieter hour.
- **Also gives:** the "idle" API p95 that the Stage B gate refers to.

## Stage B: research on, one flag at a time (approval 8)

**Preflight:** `--stage B`. Keys, live mode and production hosts are still refused.

**Order (STAGING_CHECKLIST.md §3), with 24 h between steps:**
1. `INTEL_CAPTURE_ENABLED`, then `INTEL_DISCOVERY_ENABLED`;
2. then `INTEL_OUTCOMES_ENABLED`, then `INTEL_SM_ENABLED`, then `INTEL_EARLY_ENABLED`;
3. `INTEL_ALPHA_V2_ENABLED` last.

Each step repeats the Stage A measurement (same duration and hours) and must pass every gate:

| Gate (Phase 7, unchanged) | Pass when |
|---|---|
| Scanner cycle p95 | degradation **< 5 %** against the Stage A median |
| Hand-over p95 | **< 1 ms** |
| API query p95 | **≤ 2×** the Stage A (idle) p95 |
| `publisher.dropped_*` | **0**, or each one explained |
| Event-loop lag p99 (API) | no rise beyond the Stage A spread; no new worker freeze lines |
| Live-order latency | no change outside noise. Staging has no live trading, so this is checked in production shadow later, never here. |
| intel-worker | stays within 0.5 CPU and 768 MB; health gates OK or WARN; a forced FAIL (stop staging Postgres for a minute) writes a `research_throttled` row while the scanner keeps running |
| Storage | 30-day projection fits the disk with ≥ 30 % free (STORAGE_BUDGET.md) |

A failed gate stops the sequence. The flag goes back to `false`, and the bottleneck is recorded
(PERFORMANCE_OPTIMIZATION.md lists the candidates).

## Gap to close before Stage B (a code change, its own PR)

The hand-over p95 and `publisher.dropped_*` gates have **no production-path readout**. `Publisher` keeps `stats`
and `handover_us` in memory, and only the benchmarks (`bench/isolation_bench.py`, run in CI) print them. Before
Stage B, add one bounded readout:

- a `log.info("publisher: …")` every 10 minutes with p50/p95/p99 of `handover_us` and the `stats` counters, or
- the same numbers on the existing worker status.

Until then, only the CI isolation bench covers these two gates, not the staging run.

## Recording
Record the results in `docs/intelligence/TEST_REPORT.md`. For each run: the commit, the host (vCPU, RAM, disk,
steal), the start and end times, the flags, and the raw files (`stage_a_*.txt`, `api_lat.txt`, `vmstat.txt`).
