# V1 baseline report

## Verdict: not enough data yet. No baseline result is claimed.

Date: 2026-12-02. Branch `feature/alpha-intelligence-v2`.

The only database available to this work was the local development copy (`backend/alpha_scanner.db`): 5 tokens,
6 score records and 3 signals from a single minute on 2026-11-25 (test fixtures). The production database (on the
VPS, PostgreSQL) was deliberately **not** read or touched. Running the full pipeline on a scratch copy of the dev
database gave:

| Step | Result |
|---|---|
| `backfill-legacy` | 6 feature snapshots, 4 events (3 `v1_baseline`, 1 `v1_research_legacy`), 5 price points; 1 security audit refused as look-ahead (fetched after the score) |
| `coverage` | 3 V1 events, 0 measured horizons |
| `baseline --horizon 24h` | `enough_data: false` — "Not enough measured V1 outcomes for a baseline (need >= 30 complete at 24h)" |
| `backtest` (V1 default config) | done; 1 filled trade, 2 events without any price path (kept, `no_fill_price`); net n = 1, `insufficient: true` |

These numbers prove the pipeline runs end to end on a pre-V2 schema. They say **nothing** about V1's quality.

## How the baseline will be produced

1. Enable `INTEL_CAPTURE_ENABLED=true` and `INTEL_OUTCOMES_ENABLED=true` (lean profile first, see
   DATA_DICTIONARY.md). Optionally `python -m app.intel.cli backfill-legacy` on the server to reconstruct history
   from existing tables (biased for non-signalled tokens; kept as `v1_research_legacy`), then
   `backfill-candles` for V1 signals with thin paths (GeckoTerminal, budgeted).
2. Wait until at least 30 V1 signals have a COMPLETE 24h outcome (at ~50 signals/day: about 2 days; 7d horizons
   need a week more). Each breakdown group needs its own 30 to be read as a result.
3. Read Research → V1 baseline, or `GET /api/research/baseline?horizon=24h` (also 1h, 6h, 72h, 7d), or
   `python -m app.intel.cli baseline`.

## What the report contains (already implemented)

* Overall V1: events, complete / unavailable / pending, gross and net mean (bootstrap CI), median, net win rate
  (Wilson CI), target-before-stop rate (+50 % / −20 % by default; any of the research grid), ambiguous count, rug rate.
* Signal level: precision (Wilson CI); recall and FPR only from live research events with sampled negatives.
* Breakdowns: chain · token age (<1h, 1–6h, 6–24h, 1–7d, >7d) · liquidity (<25k, 25–100k, 100–500k, >500k) ·
  market cap (<100k, 100k–1M, 1–10M, >10M) · score band (<50, 50–59, 60–69, 70–74, 75–79, 80–89, 90–100; uses the
  research events too) · smart money (tracked / inferred / none / unknown) · security (clean / flags / danger /
  unknown) · curve status (bonding / graduated / not_curve) · time of day UTC (6h blocks) · market regime
  (risk_on / neutral / risk_off / unknown) · latency (snapshot to decision).
* Feature research (`GET /api/research/features`): missingness per feature, Spearman vs net return, quintile
  conditional means, weekly stability, V1 ablation (AUC without each category). Research only.

Groups with fewer than 30 measured events are marked `insufficient` and greyed out on the dashboard.
