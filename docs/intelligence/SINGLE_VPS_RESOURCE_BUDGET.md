# Single-VPS research stack: resource budget

Host figures are from the read-only inspection on 2026-12-04, 11:29–11:40Z. Research figures are the configured caps;
"expected" values are estimates from the benchmarks and must be confirmed on the host at Stages A–C.

## Host today (production only)

| Resource | Total | In use / free |
|---|---|---|
| vCPU | 2 | load 0.6–1.1 |
| RAM | 7.9 GB | about 3.1 GB available; production containers: api ~137 MB, worker ~307 MB, postgres ~187 MB, redis ~12 MB, dashboard ~59 MB |
| Swap | — | **1.9–2.0 GB in use already** (see the risk below) |
| Disk | — | 32–33 GB free |

## CPU

| Container | Cap (`cpus`) | Weight (`cpu_shares`) | Expected average (MINIMAL) | Basis |
|---|---|---|---|---|
| intel-worker | 0.50 (in-process budget 0.25 under `lean`) | 128 | 1–3 % of one vCPU | about 0.3 s of CPU per full capture (benchmark); one full capture every 5 min and small event captures every cycle; one outcome pass a minute |
| research-postgres | 0.25 | 128 | 1–2 % | writes of the above; autovacuum with 1 worker |
| research-redis | 0.10 | 128 | < 0.5 % | stream appends and reads |
| research-guard | 0.20 | 128 | < 0.5 % | one sample every 15 s (0.2 so its Python start and health check stay fast; measured in CI) |
| research-relay (Stage D) | 0.10 | 128 | < 1 % | one blocking read per second |
| **Sum of caps** | **1.15** | | | |
| **Aggregate cap (slice)** | **0.75 vCPU** (`CPUQuota=75%`) | `CPUWeight=20` | **about 3–6 % of one vCPU (≈ 2–3 % of the host)** | |
| Host exporter (Stage B, production side) | `CPUQuota=20%` | `Nice=10` | about 1–2 % of one vCPU (docker exec, psql, one inspect, every 30 s) | to be measured at Stage B |

Production keeps weight 1024 per container, so under contention production gets about 8× research's share,
whatever the caps are.

## Memory

| Container | Limit (no swap) | Expected RSS | Basis |
|---|---|---|---|
| intel-worker | **576 MB** (brief: 512–768) | 120–150 MB | benchmark RSS 122–140 MB; soft limit (`lean`) 384 MB skips engine passes |
| research-postgres | 320 MB | 80–150 MB | 64 MB `shared_buffers`, 16 connections, 2 MB `work_mem` |
| research-redis | 96 MB (Redis `maxmemory` 64 MB) | 5–30 MB | bounded streams |
| research-guard | 128 MB | 60–80 MB | Python + SQLAlchemy + redis |
| research-relay (Stage D) | 128 MB | 50–70 MB | |
| **Sum of limits** | **1,248 MB** | | |
| **Aggregate cap (slice)** | **1,280 MB** (`MemoryMax`), `MemoryHigh` 1,152 MB, `MemorySwapMax=0` | **about 350–500 MB** | |

Host headroom:

- available 3.1 GB → about 2.6–2.75 GB with research at the expected size;
- about 1.85 GB with research at every cap.

**Risk:** the host already has 1.9–2.0 GB in swap, so production is already under memory pressure at times.
Research cannot swap, and the kernel kills research first (`oom_score_adj` 800), but research memory still
reduces production's page cache. The guard reacts as follows:

| Condition | Guard level |
|---|---|
| `psi_mem_some_avg10` > 5 % | SHED |
| > 10 % | ESSENTIAL |
| > 20 % (or `full` > 5 %) | PAUSE |
| MemAvailable < 1,500 MB | SHED |
| < 1,000 MB | ESSENTIAL |
| < 700 MB | PAUSE |

**Stage A must measure memory PSI with research at OFF** before anything else. If production alone already sits
above the SHED threshold, research stays at MINIMAL at most, and that is a finding for the owner.

## Storage (budget 5 GB)

Per-unit sizes are from `STORAGE_BUDGET.md`, measured on PostgreSQL 16 in CI:

- full capture: 631 KB on disk (300 candidates) and 878 KB of WAL;
- raw tick: 805 B;
- Alpha V2 evaluation: 18.1 KB.

Rates are upper bounds:

- 288 full captures a day (every 5th 60 s cycle);
- about 1,000 signal events a day, each with its outcome rows (about 3 KB);
- about 50,000 outcome price points a day (about 150 B each).

Smart Money and early-discovery tables have **not been measured** and are estimated.

| Item | MINIMAL (steady state) | BALANCED (steady state) | Retention |
|---|---|---|---|
| Candidate snapshots (captures) | 1.27 GB (7 d × 182 MB) | 0.91 GB (5 d) | `intel_retention_days` 7 / 5 |
| Signal events + outcomes | 0.36 GB (120 d × 3 MB) | 0.36 GB | `intel_retention_signal_days` 120 |
| Outcome price points | 0.10 GB | 0.10 GB | with snapshots, or kept with their signals |
| Raw ticks | — | 0.09 GB (6 h at ≤ 300/min) | `intel_tick_retention_hours` 6 |
| Tick bars | — | 0.35 GB (7 d, estimate) | `intel_tick_bar_retention_days` 7 |
| Smart Money tables | — | 0.30 GB (estimate, unmeasured) | `intel_sm_retention_days` 60 |
| Early discovery events | — | 0.20 GB (estimate, unmeasured) | |
| WAL (`max_wal_size` 256 MB) | 0.32 GB | 0.32 GB | recycled |
| Container logs (5 × 3 × 10 MB) | 0.15 GB | 0.15 GB | rotated by Docker |
| Subtotal | 2.20 GB | 2.78 GB | |
| + 20 % table and index bloat between vacuums | **2.6 GB (53 %)** | **3.3 GB (67 %)** | |
| EXTENDED: Alpha V2 at 30 tokens/pass, sample 0.1, 7 d | — | + about 0.9 GB → **about 4.4 GB (88 %): ESSENTIAL** | `intel_alpha_v2_retention_days` 7 |

Throttling acts before the budget is reached:

| Storage share | Level | What remains |
|---|---|---|
| 70 % (3.5 GB) | SHED | Smart Money, early discovery and Alpha V2 stop |
| 85 % (4.25 GB) | ESSENTIAL | capture and retention only |
| 95 % (4.75 GB) | PAUSE | gap records only |

**EXTENDED does not fit in 5 GB on this host.** BALANCED fits with about 3 points of margin below SHED, on
estimates for two of its tables.

The budget counts the database, the WAL directory (`pg_ls_waldir`) and the configured log bound. Container images
(the backend image is shared with production's build cache; postgres and redis images already present) and the
Docker build cache are outside the 5 GB and are checked at Stage A with `docker system df`.

### Statistical cost of the shorter retention

| Change | Cost |
|---|---|
| Snapshots 7 d (MINIMAL) or 5 d, instead of 90 d | Re-scoring past candidates with a new feature is possible only inside that window. Questions fixed in advance are unaffected: they use the signal events and outcomes, kept 120 d. |
| Signal events and outcomes 120 d, instead of 365 d | Regime comparisons need the data before it ages out (about 4 months). The ≥ 700 independent tokens per arm target (`VALIDATION_PROTOCOL.md`) is reached well before 120 d at the expected event rate, if events arrive as projected. Not verified: no production data yet. |
| Ticks 6 h raw, then 1-minute bars for 7 d | Sub-minute microstructure studies only over the last 6 h. Bar-level features are unaffected. |
| Alpha V2 evaluations 7 d (EXTENDED) | Fewer re-evaluations for ablations. The first evaluation of each population event is kept. |
| Downsampling | Raw ticks go to 1-minute bars (existing). Snapshots are not downsampled; they are dropped after the window. |

Writes are batched (`INTEL_BATCH_ROWS`, `lean` 100 rows per transaction), retention deletes in batches of 5,000,
and every queue is bounded.

## Throttle thresholds

The `research only` guard, `app.intel.guard.DEFAULT_RULES`. A rule exits at threshold × 0.8 (for lower-is-worse
rules, threshold ÷ 0.8).

| Metric | SHED | ESSENTIAL | PAUSE | Required (missing means PAUSE) |
|---|---|---|---|---|
| PSI cpu some avg10 (%) | 40 | 60 | 80 | yes |
| PSI memory some / full avg10 (%) | 5 / 1 | 10 / 3 | 20 / 5 | yes |
| PSI io some / full avg10 (%) | 20 / 5 | 35 / 10 | 50 / 20 | yes |
| MemAvailable (MB, lower is worse) | 1,500 | 1,000 | 700 | yes |
| Disk free (GB, lower is worse) | 12 | 8 | 5 | yes |
| Production PostgreSQL round trip (ms) | 20 | 50 | 100 | yes |
| Production Redis round trip (ms) | 5 | 20 | 50 | yes |
| Production API `/healthz` (ms) | 250 | 500 | 1,000 | yes |
| Scanner cycle p95, 15 min / 24 h | 1.10 | 1.25 | 1.50 | yes |
| Age of the last scanner cycle (s) | 120 | 240 | 360 | yes |
| Production restarts / OOM kills since the last sample | — | — | ≥ 1 | yes |
| Research restarts / OOM kills | ≥ 1 / — | — / ≥ 1 | — | no |
| Research storage share of 5 GB | 0.70 | 0.85 | 0.95 | yes |
| Research stream depth (messages) | 500 | 1,000 | 1,500 | no |
| Research oldest entry (s) | 120 | 300 | 600 | no |
| Provider quota share | 0.80 | 0.95 | 1.0 | no |

Telemetry older than 120 s pauses research. Recovery needs a 300 s cooldown and 4 calm samples per level. More
than 6 level changes an hour holds the level for 30 min.

The runtime guard watches the scanner's cycle-time *ratio*. A real cycle depends on the network and varies more
than the synthetic benchmark, so its thresholds are wider than the ≤ 5 % acceptance gate, which belongs to the
benchmark and to Stage C's paired measurement.
