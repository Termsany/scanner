# Storage budget (Phase 9)

Measured on PostgreSQL 16 in CI (`bench/storage_bench.py`, run 47010975809, commit 72dbacd). Synthetic data;
**on-disk bytes** (heap + TOAST + indexes, `pg_total_relation_size` deltas after `ANALYZE`) and WAL
(`pg_wal_lsn_diff`), not JSON length. Volumes are assumptions, printed with the projection.

## Per unit

| Unit | On disk | WAL written |
|---|---|---|
| Alpha V2 evaluation (with its signals, transitions, regimes, events) | **18.1 KB** | 18.7 KB |
| Full capture (300 candidates: observations, feature snapshots, price points) | 631 KB (2.1 KB per candidate) | 878 KB |
| Raw tick | 805 B | 1.1 KB |

Stored (compressed) size of the big Alpha V2 columns, average per row: `inputs` 2.7 KB (raw JSON 9.9 KB),
`components` 2.4 KB, `features` 1.2 KB, `explanation` 1.2 KB, `gates` 0.5 KB.

Phase 9 optimisation: snapshot encoding v2 (exact integer microseconds, indexed sources) cut the raw JSON of an
evaluation from 27.2 to 23.5 KB and of its inputs from 12.7 to 8.9 KB; reproduction is unchanged (tested). On
disk, TOAST compression already brings the inputs to 2.7 KB.

Backup: `pg_dump -Fc` is **4.5 %** of the database size on this data (2.5 MB / 55 MB).

## Retention (what is deleted)

| Data | Kept | Setting |
|---|---|---|
| Alpha V2 evaluations | 30 days; then only the first evaluation of each comparison-population event and those an episode or transition names, up to 365 days | `INTEL_ALPHA_V2_RETENTION_DAYS`, `INTEL_RETENTION_SIGNAL_DAYS` |
| Captures (observations, snapshots, price points) | 90 days (rows a kept signal references stay) | `INTEL_RETENTION_DAYS` |
| Raw ticks | 48 hours, then one-minute bars | `INTEL_TICK_RETENTION_HOURS` |

Deletes run in batches of 5,000 with a commit per batch (no long transaction, no WAL burst).

**Defect found by this measurement and fixed:** before Phase 9, every evaluation linked to a population event or
an episode was kept for a year. A sampled token stays sampled for the whole hour, so ~12 passes per token-hour were
kept: retention deleted **0 of 48** synthetic evaluations. Now it deletes **41 of 48** (kept share 14.6 % at a
synthetic sample rate of 1.0; production default 0.25, so the real share should be lower).

## Projection (upper-bound volumes)

Assumptions: 28,800 Alpha V2 evaluations/day (100 tokens × 288 passes; unchanged tokens are skipped, so the real
figure is lower), 288 full captures/day (every 5th cycle), 500,000 ticks/day.

| Horizon | Alpha V2 (30 d window) | Alpha V2 kept beyond 30 d | Captures | Raw ticks | **Total** | One compressed backup |
|---|---|---|---|---|---|---|
| 7 days | 3.7 GB | 0 | 1.3 GB | 0.8 GB | **5.7 GB** | 0.3 GB |
| 30 days | 15.6 GB | 0 | 5.5 GB | 0.8 GB | **21.9 GB** | 1.0 GB |
| 90 days | 15.6 GB | 4.6 GB | 16.4 GB | 0.8 GB | **37.4 GB** | 1.7 GB |
| 365 days | 15.6 GB | 25.5 GB | 16.4 GB | 0.8 GB | **58.3 GB** | 2.6 GB |

WAL written: ~1.3 GB/day (recycled; matters for replication and point-in-time backups).

Not measured here: Smart Money tables, early-discovery events, tick bars, wallet tables.

## What to do with it

* The health gate pauses research at a 40 GB database. At these upper-bound volumes that is reached around day
  125. Before production capture (Stage F): measure the real evaluation rate in staging (Stage C) and either
  confirm the disk, or lower `INTEL_ALPHA_V2_SAMPLE_RATE` / `INTEL_ALPHA_V2_TOKENS_PER_PASS`, or shorten the
  long-term retention of population anchors (owner decision: they are the validation data).
* Staging must re-run the benchmark against its own scratch database (STAGING_CHECKLIST.md) and record the
  real per-day volumes.
