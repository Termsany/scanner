# Performance optimization: research vs. the scanner (Phase 5, §2)

## What was wrong (root causes, found in the Phase 3/4 benchmark)

1. **Shared pool.** Research used the scanner's own SQLAlchemy pool, so a long research step could hold a
   connection the scanner needed.
2. **Whole-step transactions.** Capture and the Smart Money engine wrote a full step in one transaction. On SQLite
   this held the single writer lock for up to 14 s. The outcome tracker held a transaction open across DexScreener
   HTTP calls.
3. **N+1 queries.** Attribution and token scoring looked up registry state, metrics and clusters once per row.
4. **CPU on the event loop.** The scanner worker runs everything on one asyncio loop: the scanner, LiveTrader
   (real money), the paper engines and the research engines. Wallet evaluation, graph building, clustering and
   capture record building ran on that loop. INSERT statements were compiled per chunk.

## What changed

| Fix | Where |
|---|---|
| Separate research pool: 2 connections, no overflow. On PostgreSQL also `statement_timeout` 15 s, `lock_timeout` 2 s, `idle_in_transaction_session_timeout` 60 s and `application_name=sirb-intel`. | `app/intel/db.py` |
| Short transactions: one commit per `INTEL_BATCH_ROWS` (250), with the cursor committed alongside its rows | engine steps, attribution, token scores, copy outcomes |
| No transaction across network calls: the outcome tracker reads ids, fetches prices with no session open, then writes each batch | `app/intel/outcomes.py` |
| Batched point-in-time lookups (one query per batch, then bisect in memory) | `app/intel/sm/pit.py` |
| Event-loop pacing: yield every 4 ms of work; 20 ms pause between batches | `app/intel/pace.py` |
| CPU-heavy work in a worker process (spawn); falls back to a thread when arguments do not pickle or the pool breaks | `pace.offload`, `INTEL_OFFLOAD` |
| One cached Core INSERT, executemany + `RETURNING`, 200 rows per chunk, yielding between chunks | `app/intel/store.py` |
| Indexes for the hot research reads | `ix_intel_sm_tx_chain_time`, `ix_intel_sm_edge_avail`, `ix_intel_sm_entry_detected` |

The early-discovery engine (Phase 5/6) follows the same rules. It uses the research pool, holds a lease, runs
bounded passes and short transactions, and keeps a bounded tap queue.

## Results: PostgreSQL 16, GitHub ubuntu-latest runner (4 vCPU AMD EPYC, 16 GB, measured in Phase 9; earlier text said 2 vCPU without measuring), synthetic, median of 3 runs

Measured in CI run 46931603684 (`bench/intel_bench.py --only contention`, compared with `bench/compare.py`). The
"before" column is commit 3e2105d, checked out and run on the same runner in the same job.

| Metric | Before (3e2105d) | After, thread offload | After, process offload (default) |
|---|---|---|---|
| Scanner cycle p50 while research runs | 10.1 ms | 10.8 ms | 10.2 ms |
| Scanner cycle p95 while research runs | **88.8 ms** | 42.4 ms | **46.4 ms** |
| Scanner cycle max | 432 ms | 163 ms | 277 ms |
| Scanner cycle p95 when idle (same run) | 13.7 ms | 17.8 ms | 12.2 ms |
| Event-loop lag p99 while research runs | **108 ms** | 29 ms | **13 ms** |
| Event-loop lag max | 281 ms | 129 ms | 115 ms |
| One Smart Money engine pass | 12.8 s | 3.6 s | 4.8 s |

A "scanner cycle" is 8 reads, 1 write and about 3 ms of CPU, run on the same loop as research.

A second CI run (46934457221, again median of 3) gave the same direction:

| Metric | Before | After |
|---|---|---|
| Scanner p95 under load | 44.8 ms | 20.2 ms |
| Lag p99 | 110 ms | 11 ms |
| Smart Money pass | 13.4 s | 4.4 s |

Absolute values vary between runner runs, so compare within a run.

**Early engine** (same run, one pass over 12,200 synthetic stream items and 200 tokens):

* the pass took 3.7 s;
* scanner p95 was 37 ms during it, with no scanner errors;
* event-loop lag p99 was 31 ms, max 73 ms.

Other measurements:

* **Hand-over** from the scanner cycle to capture: p50 24 µs, p95 43 µs. Target: under 1 ms. **Met.**
* **Memory:** heap 25 KB after 10 passes and 26 KB after 40. Stable.
* **Queues:**
  - The capture queue and the discovery tap are bounded.
  - Overflow is counted. It becomes `captures_dropped_24h` for capture and a `tap_overflow` gap row for the tap.
  - Nothing is lost silently.

## Targets

| Target | Result |
|---|---|
| Hand-over p95 under 1 ms | **met**: 43 µs |
| No silent capture loss, no unbounded queue, stable memory | **met** |
| Ordinary query p95 under load below 20 ms, or at most 2× idle | **not met**: 46 ms vs. 12 ms idle (3.8×). It was 88.8 ms (6.5×) before. |
| Scanner cycle p95 degradation below 5 % | **not met** |

## Why the last two targets are not met (bottleneck)

* **One event loop for everything.** The scanner, the live trader, the paper engines and research all share one
  asyncio loop. Moving CPU to a worker process (lag p99 108 → 13 ms) cut the loop stall. What remains is I/O on
  the same loop and the same database: a research write and a scanner read still queue behind each other inside
  PostgreSQL and asyncpg.
* **A shared 4-vCPU runner** (corrected in Phase 9; it was described as 2 vCPU). The worker process, PostgreSQL and the benchmark share four cores with other runner work. Production hardware
  differs, so staging must measure it.
* **SQLite** (local development) has a single writer. Contention there is structural; it is not a production
  concern.

The remaining step was to run research in **its own process**. Phase 7 did that; see below.

## Settings

`INTEL_DB_POOL_SIZE` (2), `INTEL_DB_POOL_TIMEOUT` (10 s), `INTEL_DB_STATEMENT_TIMEOUT_MS` (15000),
`INTEL_DB_LOCK_TIMEOUT_MS` (2000), `INTEL_DB_IDLE_TX_TIMEOUT_MS` (60000), `INTEL_BATCH_ROWS` (250),
`INTEL_YIELD_MS` (4), `INTEL_PAUSE_MS` (20), `INTEL_OFFLOAD` (process | thread | inline),
`INTEL_OFFLOAD_WORKERS` (1).

## Phase 7: research worker process

Research now runs in the `intel-worker` service ([RESEARCH_WORKER.md](RESEARCH_WORKER.md)). The scanner only
puts a message on a bounded local queue.

`bench/isolation_bench.py` runs the same synthetic workload both ways, on the same PostgreSQL 16 and Redis 7 in CI:

* **in-process:** research engines on the scanner's event loop and in the scanner's process, as before Phase 7;
* **isolated:** a real OS subprocess (`bench.isolation_worker`) with trading secrets stripped from its environment,
  consuming the Redis streams; it includes a kill-and-restart recovery test.

`bench/compare_isolation.py` reports the medians of 3 runs and **PASS / FAIL against the unchanged targets**:

* scanner cycle p95 degradation below 5 %;
* hand-over p95 below 1 ms;
* ordinary query p95 at most 2× idle;
* no capture loss, no publisher drops, bounded backlog, no scanner errors;
* exactly-once after a worker restart.

CI prints a FAIL rather than failing the job, because the runner is shared and noisy. `--enforce` exits 1 on any
FAIL (for staging).

### Results: CI run 46996397105 (commit 5043b52), PostgreSQL 16 + Redis 7, GitHub ubuntu-latest runner (this run did not record its hardware; the same runner class measured 4 vCPU / 16 GB in Phase 9. First written as "2 vCPU" without measuring), synthetic, median of 3

| Metric | In-process (before Phase 7) | Isolated worker (Phase 7) |
|---|---|---|
| Scanner cycle p95, idle | 7.64 ms | 7.54 ms |
| Scanner cycle p50 / p95 / p99 / max while research runs | 12.48 / 20.78 / 39.81 / 119.16 ms | 8.71 / 10.45 / 21.16 / 92.99 ms |
| **Scanner cycle p95 degradation** | **173.9 %** | **36.0 %** |
| Ordinary query p95, idle → under research | 0.78 → 2.11 ms (2.7×) | 0.77 → 0.99 ms (1.28×) |
| Event-loop lag p99 / max | 11.75 / 80.11 ms | 4.08 / 58.48 ms |
| Hand-over p95 | 13.8 µs | 27.2 µs (queue + publisher) |
| Scanner-process CPU during research | 5.2 s | 4.1 s |
| Captures written / submitted, scanner errors | 10 / 10, 0 | 10 / 10, 0 |
| Max stream backlog, publisher drops | — | 9, 0 |
| Worker: throughput, CPU, RSS | — | 9.35 captures/s, 4.03 s, 122 MB |
| Restart recovery: exactly once, time to drained | — | true, 61.9 s |

**Acceptance (targets unchanged):**

| Target | Result |
|---|---|
| Scanner cycle p95 degradation < 5 % | **FAIL**: 36.0 % (was 173.9 %) |
| Hand-over p95 < 1 ms | PASS: 27 µs |
| Ordinary query p95 ≤ 2× idle | PASS: 1.28× (was 2.7×) |
| No capture loss | PASS |
| No publisher drops | PASS |
| Bounded backlog | PASS: 9 |
| No scanner errors | PASS |
| Exactly once after a restart | PASS |

The restart drain takes about 62 s because a dead consumer's pending messages are claimed after
`INTEL_BUS_CLAIM_IDLE_MS` (60 s). That is by design. Lowering it would risk reclaiming from a slow, live consumer.

### Why the scanner target is still not met (bottleneck)

* **Not the event loop.** The scanner process no longer runs research. Lag p99 is 4 ms and query p95 is 1.28×
  idle.
* **Shared CPU on a 4-vCPU runner** (corrected from "2-vCPU"). The worker used 4.0 s of CPU in a 5.4 s pass, about 0.75 of a core.
  PostgreSQL served 3.4 M tuple fetches and 11.8 k inserts in the same window, and the benchmark's scanner needs
  its own CPU. Three busy processes on a shared runner stretch a cycle of 8 reads, 1 write and about 3 ms of CPU. The
  median rises 23 % and the tail more.
* **Shared PostgreSQL.** Research reads and writes use the same buffers and WAL as the scanner. Block reads stayed
  low (43): this is CPU and lock time in PostgreSQL, not disk.

The two cannot be separated on this runner, so staging on the VPS must measure them
([STAGING_CHECKLIST.md](STAGING_CHECKLIST.md) §2).

**Smallest viable infrastructure change, in order (none applied; each needs the owner's approval):**

1. **CPU placement, no new infrastructure.** Give `intel-worker` a `cpuset` on a core the API and PostgreSQL do not
   prefer, and lower its quota from `cpus: 1.0` to 0.5. Research passes take longer; they are bounded and run in
   the background. Measure in staging.
2. **Throttle on scanner latency.** The worker already skips passes when the research database ping exceeds
   `INTEL_WORKER_THROTTLE_DB_MS`. That threshold (250 ms) could be lowered to a value near the scanner's own query
   p95. A config change, measured in staging.
3. **Only if 1 and 2 are not enough:** a PostgreSQL streaming read replica for research reads. That is new
   production infrastructure and is not proposed without approval.


## Phase 9: resource profiles and the scanner p95 target

Measured in CI run 47006919800 (4 vCPU / 16 GB, 5 runs per profile); full table and analysis in
[RESOURCE_PROFILES.md](RESOURCE_PROFILES.md).

* Scanner p95 degradation, median of 5: in-process 189.2 %, `full` 25.3 %, `balanced` 44.6 %, `lean` 40.2 %:
  **FAIL** for every profile against the unchanged < 5 % target. All other targets pass.
* The scanner's p95 *with* research is 10.2–10.5 ms under every profile; the spread in the percentage comes from
  the idle baseline. The profiles cut the tail (p99 19.8 → 12.0 ms; loop lag p99 5.0 → 2.8 ms) but not the p95.
* The worker's CPU is ≈ 4 s whatever the profile; what the quota cannot bound is the PostgreSQL backend work
  research causes on the shared database. That is the identified bottleneck (to confirm on the VPS).
* Minimum infrastructure to meet the target, if staging confirms it: research PostgreSQL apart from the scanner's,
  on pinned cores, or a VPS with ≥ 4 dedicated vCPUs (RESOURCE_PROFILES.md). Nothing applied.

Other Phase 9 performance changes: snapshot encoding v2 (exact integer microseconds and indexed sources; raw
evaluation JSON 27.2 → 23.5 KB, inputs 12.7 → 8.9 KB, reproduction unchanged), retention deletes in batches of
5,000 with a commit per batch (no long lock), and an on-disk storage benchmark ([STORAGE_BUDGET.md](STORAGE_BUDGET.md)).
