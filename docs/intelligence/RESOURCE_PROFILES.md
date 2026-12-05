# Research worker resource profiles (Phase 9)

`app/intel/resources.py`. Applied only by the research worker process (`intel-worker`); the scanner, API and live
trader never call it. Selected with `INTEL_WORKER_PROFILE` (default `full` = Phase 7 behaviour).

## Profiles

| Profile | In-process CPU quota | nice | DB sessions / pool | Batch rows | Memory soft limit | Intended use |
|---|---|---|---|---|---|---|
| `full` | none | 0 | 2 / 2 | 250 | 640 MB | Phase 7 behaviour; a host with spare cores |
| `balanced` | 0.5 core | 10 | 2 / 2 | 250 | 512 MB | **staging default**; shared VPS |
| `lean` | 0.25 core | 19 | 1 / 1 | 100 | 384 MB | a VPS where the scanner must win every contention |

Limits only ever shrink: a profile can lower `INTEL_MAX_DB_SESSIONS`, `INTEL_DB_POOL_SIZE`, `INTEL_BATCH_ROWS`
and `INTEL_OFFLOAD_WORKERS`, never raise them. Overrides: `INTEL_WORKER_CPU_QUOTA`, `INTEL_WORKER_NICE`.

* **CPU quota** (`CpuBudget`): process CPU time is compared with monotonic wall time over a 1 s window; when the
  worker is ahead it sleeps cooperatively in the pacer and in the consume loop. Works without container limits;
  Docker's `cpus:` (`INTEL_WORKER_CPUS`, 0.5 in staging) is the outer bound. With a quota set, process offload
  is forced to inline (a helper process would escape the in-process budget). Every throttle is counted
  (`resources.cpu_budget` in the heartbeat).
* **nice**: the kernel runs the scanner first whenever both want a core.
* **CPU affinity** (`INTEL_WORKER_CPU_AFFINITY`, e.g. `1` or `2-3`): validated against `os.sched_getaffinity`;
  cores the container does not have, unparsable specs and unsupported platforms are **refused and reported**,
  never guessed. Not set by default: a core choice must come from the VPS's real topology.
* **Memory soft limit**: above it the worker skips engine passes (recorded); `mem_limit` (768 MB) is the hard bound.
* **Backpressure** is unchanged: bounded streams; drops are counted; no unbounded backlog and no silent loss.

## Benchmark

`bench/isolation_bench.py --profiles full,balanced,lean` runs the Phase 7 isolation benchmark once in-process and
once per profile (the worker subprocess applies the profile exactly as `intel-worker` does), and
`bench/compare_isolation.py` reports the median and min–max per profile against the **unchanged** targets.
Synthetic workload: a scanner loop (8 reads, 1 write, ~3 ms CPU per cycle) while research processes 10 full
captures (300 candidates) and a smart-money pass, PostgreSQL 16 and Redis 7 on the same runner.

### Results: CI run 47006919800 (commit 21585a0), 5 runs per profile

Hardware, printed by the job: GitHub ubuntu-latest, **4 vCPU** (`nproc` 4), 16 GB RAM (15,982 MB), PostgreSQL 16 and
Redis 7 as service containers on the same machine. Synthetic workload, identical for every profile. Median
[min–max] of 5 runs.

| Metric | In-process | `full` | `balanced` (0.5 core) | `lean` (0.25 core) |
|---|---|---|---|---|
| Scanner p95 degradation (target < 5 %) | 189.2 % | 25.3 % [20.4–53.2] | 44.6 % [13.5–47.5] | 40.2 % [15.3–43.3] |
| Scanner cycle p95 with research | 20.82 ms | 10.49 [10.32–11.05] | 10.41 [10.22–10.51] | 10.23 [8.96–10.42] |
| Scanner cycle p99 with research | 25.76 ms | 19.81 [12.54–24.99] | 13.02 [12.27–14.03] | 11.98 [10.95–12.48] |
| Event-loop lag p99 | 12.18 ms | 4.99 [3.66–6.79] | 3.98 [3.25–4.78] | 2.84 [2.71–2.93] |
| Query p95 / idle (target ≤ 2×) | 2.86× | 1.24× | 1.24× | 1.27× |
| Hand-over p95 (target < 1 ms) | 12 µs | 23 µs | 13 µs | 12 µs |
| Research wall time (10 captures + SM pass) | — | 5.12 s | 6.87 s | 14.01 s |
| Worker throughput | — | 9.24 captures/s | 6.33 | 3.27 |
| Worker CPU | — | 3.95 s | 4.03 s | 4.21 s |
| Worker RSS | — | 122.6 MB | 140.3 MB | 140.3 MB |
| CPU-budget throttles (sleep) | — | — | 141 (1.6 s) | 234 (7.8 s) |
| Captures written / submitted, scanner errors, drops, max backlog | 10/10, 0, —, — | 10/10, 0, 0, 9 | 10/10, 0, 0, 9 | 10/10, 0, 0, 9 |

Restart recovery (tested once per run, on the first isolated run): exactly once, drained in 61.5 s.

**Acceptance (targets unchanged): every profile FAILS the < 5 % scanner p95 target; all other targets PASS.**

Earlier run 47003962684 (3 runs per profile) gave `lean` a median of −6.5 % [−47.2–15.3]; with 5 runs it is
40.2 %. A 3-run median on a shared runner is not a result, which is why CI now runs 5.

**Repeat runs (5 runs each, same workload):** run 47008845811 — full 37.3 % [−0.6–41.9], balanced 28.6 %
[25.5–33.3], lean 28.9 % [2.3–32.9], p95 with research 9.1–9.2 ms for all, p99 20.7 / 11.1 / 10.9 ms. Run
47010975809 was disturbed by the runner (p99 up to 245 ms for every profile; medians 2.6 / 6.6 / 11.7 % with ranges
from −75 % to +741 %) and is not evidence either way. The profile ranking changes between jobs; the p99 and loop
lag improvement of `balanced` / `lean` repeats.

### What the numbers say (bottleneck)

1. **The degradation percentage is dominated by noise in the idle baseline.** The scanner's p95 *with* research
   is 10.2–10.5 ms under every profile (spread < 0.6 ms), while the computed degradation ranges from 13 % to 53 %
   because the idle p95 measured before each profile moves between ~7 and ~9 ms.
2. **The tail improves with the profile, the p95 does not.** p99 falls from 19.8 ms (`full`) to 13.0 ms
   (`balanced`) and 12.0 ms (`lean`); event-loop lag p99 from 5.0 to 2.8 ms. The CPU budget removes bursts.
3. **The remaining ~2.5 ms on the p95 is not the worker's CPU.** The worker's total CPU is the same under every
   profile (≈ 4 s); the quota only spreads it over 5 → 14 s. The PostgreSQL backends that serve research's queries
   (≈ 3.4 M tuple fetches, 11.9 k inserts per run) are separate processes the worker's quota, nice value and
   affinity do not bound, and the scanner's cycle waits on the same PostgreSQL. This is the hypothesis staging
   must confirm with `pg_stat_statements` and per-process CPU on the VPS.

### The 0.5-CPU profile (`balanced`), as asked

Research stays fully functional (no drops, no backlog growth, all captures written) at 69 % of `full`'s
throughput; tail latency improves (p99 −34 %); p95 does not improve; the < 5 % target is not met on this runner.

### Minimum infrastructure for the < 5 % target (none applied; owner approval needed)

The target cannot be shown on a shared 4-vCPU runner where the scanner, research, PostgreSQL and the benchmark
share cores and one PostgreSQL. In order of cost:

1. **Staging measurement first** (no new infrastructure): `balanced` + `cpus: 0.5` + an affinity pin chosen from
   the VPS topology, measured over 24 h of real cycles (`scanner_runs`, 60 s cycles, not the 8 ms synthetic loop).
   A 2.5 ms shift on a real cycle of seconds is far below 5 %; the synthetic loop exaggerates relative impact.
2. **Research PostgreSQL apart from the scanner's** — a second PostgreSQL container for the `intel_*` tables on
   its own pinned core(s) of the same VPS. Removes the shared-backend contention found above. No paid service.
3. **A VPS with ≥ 4 dedicated vCPUs**: scanner + API + main PostgreSQL on 2 cores, research worker + research
   PostgreSQL on the other 2.

### Recommended staging configuration

`INTEL_WORKER_PROFILE=balanced`, `INTEL_WORKER_CPUS=0.5`, `INTEL_WORKER_MEM=768m`, affinity unset until the
VPS topology is known, health gates on. Move to `lean` if Stage B's scanner p95 fails; then option 2 above.
