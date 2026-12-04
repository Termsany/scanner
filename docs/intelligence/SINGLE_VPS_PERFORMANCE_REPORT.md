# Single-VPS research stack: performance report

**Synthetic measurements on GitHub-hosted CI runners. Not a production measurement.** No number here comes from the
VPS. Stages A–D measure the real host ([SINGLE_VPS_DEPLOYMENT_RUNBOOK.md](SINGLE_VPS_DEPLOYMENT_RUNBOOK.md)).

## Method

`bench/single_vps_bench.py` and `bench/compare_single_vps.py` run in the CI job `single-vps-bench`.

- **Arrangement (the single-VPS design):**
  - the scanner workload with its PostgreSQL and Redis;
  - the research worker with its **own** PostgreSQL (0.25 CPU, 320 MB, weight 128) and its **own** Redis
    (0.1 CPU, 96 MB);
  - the relay (`app.intel.relay`) in its own process.
- **Emulated 2-vCPU host:** the benchmark, its child processes and all four database containers are pinned to
  cores 0–1 of the 4-vCPU runner.
- **Workload, two arms:**
  - *realistic*: one full capture every 5 s across 1,500-cycle segments (about 12× production);
  - *stress*: one every 0.25 s, ten per 200-cycle segment (about 240×), in bursts;
  - the scanner loop of the isolation benchmark: 8 indexed reads, 1 write and about 3 ms of CPU per cycle;
  - each capture is a full 300-candidate capture; production hands over one a minute, so both arms overload
    research relative to production;
  - captures are built before measuring, because production's scanner already holds that data; the hand-over
    and the publisher's encode and XADD on the scanner's loop are inside the measurement.
- **Repetition:**
  - 6 blocks per run, each an idle segment then a busy segment of the same number of cycles. The idle segment starts only after
    research has drained, and interleaving puts both arms under the same runner drift;
  - 5 runs per profile and arm, each profile and arm in its own CI job;
  - gates are taken on the median over runs of each run's pooled p95 degradation. The per-block median and a
    bootstrap 90 % interval over all blocks are printed too.
- **Profiles:** MINIMAL (worker `lean`: 0.25 core in-process, nice 19) and BALANCED (`balanced`: 0.5 core,
  nice 10). The measured path is capture, the continuous load. The Smart Money pass is measured by the existing
  isolation benchmark.
- **The targets are unchanged:**
  - scanner p95 degradation ≤ 5 %;
  - hand-over p95 < 1 ms;
  - query p95 ≤ 2×;
  - no silent loss, bounded queues, no worker crash, kill or OOM.

## Results

CI run 47339846310, commit `a7de072`, all jobs green. Medians over 5 runs; each run has 6 interleaved idle/busy
blocks. Safety gates are enforced in CI; the performance gates are reported, not enforced.

### Realistic arm (a full capture every 5 s over 1,500-cycle segments, about 12× production's rate)

| Measure | MINIMAL | BALANCED | Target | Result |
|---|---|---|---|---|
| Scanner p95 degradation (median of per-run pooled p95, the gated figure) | **4.08 %** (runs 0.6–7.5 %) | **2.18 %** (runs −0.1–9.1 %) | ≤ 5 % | PASS, but see below |
| Per-block median | 6.43 % | 9.66 % | | above 5 % |
| All blocks: median, 90 % bootstrap CI | 6.2 % [3.6, 8.8] | 7.9 % [7.0, 10.2] | | |
| Scanner p95 idle → busy (ms) | 9.13 → 9.56 | 10.52 → 10.70 | | |
| Scanner p99 busy (ms) | 27.4 | 14.5 | | |
| Event-loop lag p99 (ms) | 1.8 | 2.2 | | |
| Hand-over p95 | **27 µs** | **28 µs** | < 1 ms | PASS |
| Scanner query p95 ratio | 1.00× | 1.01× | ≤ 2× | PASS |
| Captures submitted / written / dropped / unaccounted | 120 / 120 / 0 / 0 | 120 / 120 / 0 / 0 | no silent loss | PASS |
| Max backlog (messages) | 1 | 2 | ≤ 400 | PASS |
| Worker exit, RSS | 0, 90 MB | 0, 90 MB | no crash, < 576 MB | PASS |
| Worker CPU per run | 3.3–3.8 s | 4.6–4.8 s | | |

**The ≤ 5 % gate is not robustly met.** The gated statistic passes for both profiles. The finer statistics, the
per-block median and the bootstrap interval over all blocks, sit above 5 % for both; for BALANCED the whole 90 %
interval is above it. Single runs range from about 0 % to 9 %. The honest reading: at about 12× production's
capture rate, research costs the scanner's p95 somewhere between 2 % and 10 % on this emulated 2-vCPU host,
centred around 5–8 %. That is too close to the target to claim it. The gate stays as written. It remains a
**blocker for Stage D**, where it is measured on the real host against the 7 days before. It does not block
Stages A–C, which add no hand-over.

### Stress arm (a full capture every 0.25 s, bursts of ten per segment, about 240× production)

| Measure | MINIMAL | BALANCED | Target | Result |
|---|---|---|---|---|
| Scanner p95 degradation (gated figure) | **65.8 %** (runs 23–76 %) | **64.5 %** (runs 19–78 %) | ≤ 5 % | **FAIL** |
| Per-block median; all blocks 90 % CI | 55.8 %; [51.5, 68.2] | 61.2 %; [37.2, 66.0] | | |
| Scanner p95 idle → busy (ms) | 11.3 → 19.7 | 12.3 → 20.2 | | |
| Hand-over p95 | 33 µs | 22 µs | < 1 ms | PASS |
| Query p95 ratio | 1.42× | 1.40× | ≤ 2× | PASS |
| Captures written / unaccounted | 300 / 0 | 300 / 0 | no silent loss | PASS |
| Max backlog; worker RSS | 9; 92 MB | 9; 92 MB | ≤ 400; < 576 MB | PASS |

The previous stress run (47338497441, commit `120fcb4`) gave 93.9 % and 97.4 % with otherwise the same picture. The
spread between the two runs is itself a finding: under overload the runner's noise is large.

**Reading.** A burst of captures takes enough of the two shared cores, and of the shared disk (the research
PostgreSQL's writes and WAL), to slow the scanner's p95 by more than half. CPU weights and caps bound research's
CPU share; they do not isolate disk IO or CPU caches, and in this benchmark the worker is a plain process (in the
deployed stack it is a container with a 0.5 CPU cap and weight 128 inside the 0.75 CPU slice). Bursts like these
are what the guard's PSI, scanner-cycle and latency rules exist for. Even then, the hand-over stays cheap, nothing
is lost and every queue stays small.

An earlier run (47337229177: 37.9 % / 9.1 %, hand-over 8.9 ms) is **invalid**. It built each capture on the
scanner's loop inside the measurement, and is listed only so that its numbers are not reused.

## Expected production overhead (estimates, to be measured at Stages A–D)

| Source | CPU | Memory | Disk / IO | Basis |
|---|---|---|---|---|
| Research stack at OFF (Stage A) | < 1 % of one vCPU (idle Python processes, an idle Postgres, guard samples every 15 s) | 300–400 MB RSS | < 100 MB | container baselines |
| Research stack at MINIMAL (Stage D) | about 3–6 % of one vCPU on average; bursts capped at 0.75 vCPU, and production wins contention 8:1 | 350–500 MB; capped at 1,280 MB, no swap | about 0.2 GB/day before retention; steady state about 2.6 GB | benchmark CPU per capture × production rate |
| Exporter (Stage B, production side) | about 1–2 % of one vCPU | < 64 MB per run | none | docker exec and psql every 30 s |
| Scanner hand-over (Stage D, production side) | a deque append (µs) plus encode and XADD on the scanner loop, once a minute for a full capture | production Redis ≤ 100 messages (proposal) | none | publisher metrics; this benchmark |

Overall expectation for MINIMAL: a few percent of one vCPU and under 0.5 GB of RAM in normal operation. The guard
sheds or pauses research before production's PSI, latency or memory figures move past the thresholds in
[SINGLE_VPS_RESOURCE_BUDGET.md](SINGLE_VPS_RESOURCE_BUDGET.md).

## Isolation results (CI job `research-stack-smoke`)

CI run 47339846310, commit `a7de072`: the stack started from `docker-compose.research.yml` on a GitHub runner
(no slice there; profile MINIMAL; the guard's cooldown cut to 5 s and recovery to 1 sample for the drills only).
**All checks and drills passed.**

| Check or drill | Result |
|---|---|
| Preflight on the rendered compose and on the raw files with the hand-over overlay | OK (warnings: profile not OFF, short cooldown, as expected on CI) |
| All four containers | running; read-only root; memory and CPU limits (pg 320 MB / 0.25, redis 96 MB / 0.1, guard 128 MB / 0.2, worker 576 MB / 0.5); `cpu_shares` 128; `oom_score_adj` 800; not privileged; no Docker socket; no published port; no added capability except Redis's four (allow-listed) |
| Network | `research-data` is internal; the guard has no egress |
| Worker filesystem | root not writable; `/tmp` bounded at 16 MB |
| No production telemetry | guard PAUSE (fail safe) |
| Redis ACL | the guard user is refused `CONFIG` |
| Fresh telemetry | the guard climbed stepwise out of PAUSE, to SHED. The runner's own PSI keeps it from reaching NORMAL; that is the guard doing its job, not a failure |
| Telemetry goes stale | PAUSE |
| Guard stopped | the worker's view: PAUSE, `fail_safe: true`, reason `no guard decision`, only `gaps` allowed |
| Research Redis stopped for 20 s | the worker stayed up and paused, then recovered |
| Worker SIGKILLed from the host | restarted by its policy (1 restart), healthy |
| 900 MB allocation inside the 576 MB worker | killed with exit 137; the host and the other containers unaffected |
| Busy loop inside the worker | 49.9 % of one core (cap 50 %) |
| Research PostgreSQL | `statement_timeout`, `max_connections`, `temp_file_limit` in force |
| All checks again after the drills | PASS |

Not covered on CI: the systemd slice's aggregate caps (`CPUQuota=75%`, `MemoryMax=1280M`), the real host's PSI and
disk, and the production exporter. Stages A–C measure those.
