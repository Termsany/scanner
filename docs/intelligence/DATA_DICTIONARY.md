# Data dictionary (Intelligence V2)

All tables are additive (`intel_*`), created by `init_db()` like every other table; no existing table changes.
All times are UTC (`timestamptz`). Prices / USD use `Dec` = `NUMERIC(38,18)` (USD totals `NUMERIC(28,8)`) on
PostgreSQL and exact decimal text on SQLite. On-chain amounts use `RawUnits` = `NUMERIC(78,0)` (any uint256;
fractional values refused). Primary keys are `BIGINT` on PostgreSQL.

## Time columns

| Column | Meaning |
|---|---|
| `event_time` | When the fact was true in the market, if the provider says (DexScreener does not: NULL) |
| `observed_at` | When Sirb received it (the cycle's market-data arrival time) |
| `provider_time` | Provider's own timestamp, when given (carried in provenance `fetched_at`) |
| `ingested_at` | Row write time |
| `available_at` | Earliest time a strategy could use the row = max(observed_at, every input's fetch time) |

Rule: a backtest / report uses a snapshot at time *t* only if `available_at <= t`.

## Tables

### intel_candidate_observations (one per candidate per captured cycle)
`observation_key` (UNIQUE, sha256(chain|address|cycle_id)), `cycle_id`, `chain`, `token_address`, `symbol`,
`stage` (DISCOVERED = no market data · REJECTED = filters / cycle cap · EVALUATED = scored), `reject_reason`
(`no_market_data`, `skip_symbol`, `low_liquidity`, `low_volume_h1`, `no_price`, `cycle_cap`, `below_threshold`,
`hard_fail`, `cooldown`), `discovery_sources`, `score_total`, `score_version`, `signalled`, `legacy_signal_id`,
`feature_snapshot_id` → snapshots, `provider`, `observed_at`, `ingested_at`.
Indexes: (chain, token_address, observed_at), (observed_at), (stage, observed_at).

### intel_feature_snapshots
`snapshot_key` (UNIQUE), `chain`, `token_address`, `feature_schema_version` (`fs-1.0.0`), `score_version`,
`score_total`, `score_badge`, `score_hard_fail`, `score_components` (category and component points + data_gaps),
`features` (JSON, names below; NULL = unknown), `provenance` (compact: `{sources: {group: {provider, fetched_at}},
status: {field: missing|stale|not_recorded|not_point_in_time}, overrides}`), `missing_fields`, `stale_fields`,
`n_missing`, `content_hash`, `source` (live | legacy_import), `event_time`, `observed_at`, `available_at`,
`ingested_at`. Indexes: (chain, token_address, available_at), (available_at).

Features (`fs-1.0.0`): market — price_usd, liquidity_usd, market_cap, fdv, volume_m5/h1/h6/h24,
price_change_m5/h1/h6/h24, buys/sells m5/h1/h24, boosts_active, token_age_minutes, dex_id, quote_symbol;
scanner — n_discovery_sources; security — is_honeypot, is_mintable, is_freezable, cannot_sell_all,
owner_can_change_balance, hidden_owner, transfer_pausable, lp_locked_pct, top10_holders_pct, holder_count,
creator_pct, buy_tax, sell_tax, rugcheck_score, n_danger_risks, security_providers; smart money —
smart_wallet_hits, smart_inferred; derived — avg_trade_usd_h1, vol_liq_h1, buy_sell_ratio_h1, mcap_liq,
curve_status (bonding | graduated | not_curve, from the pair's DEX); clock — hour_utc, weekday_utc.
Stale limits: market 10 min, security 2 h.

### intel_signal_events
`event_key` (UNIQUE), `strategy_id` (`v1_baseline` | `v1_research` | `v1_research_legacy` | `shadow:*`),
`strategy_version`, `mode` (production_v1 | research | shadow), `decision` (signalled | rejected), `state`,
`state_history` ([{state, at, reason}]), `chain`, `token_address`, `symbol`, `score`, `sample_weight`
(1/sampling rate), `signal_time`, `entry_price_usd`, `entry_liquidity_usd`, `feature_snapshot_id`,
`legacy_signal_id`, `track_until` (signal + 7d + 1h), `last_priced_at`, `created_at`, `updated_at`.
States: DISCOVERED → EVALUATED → SIGNALLED | REJECTED → TRACKING → COMPLETED | EXPIRED | DATA_UNAVAILABLE.

### intel_signal_outcomes (UNIQUE signal_event_id + horizon)
`horizon` (1m 5m 15m 30m 1h 6h 24h 72h 7d), `horizon_seconds`, `status` (COMPLETE | DATA_UNAVAILABLE | EXPIRED),
`outcome_version`, `price_usd`, `gross_return_pct`, `net_return_pct` (gross − 2.5 % research round trip),
`mfe_pct`, `mae_pct`, `max_drawdown_pct`, `time_to_peak_s`, `liquidity_change_pct`, `sellable`, `rug`,
`first_hit` ({"t{T}_s{S}": target|stop|ambiguous|neither|unknown} for T ∈ 10,20,30,50,100 and S ∈ 5,10,15,20),
`time_to_target_s`, `time_to_stop_s`, `n_points`, `max_gap_s`, `source`, `computed_at`.

### intel_price_observations (UNIQUE chain + token + ts + source)
`ts`, `interval_s` (0 = point, 900 = 15-minute candle), `price_usd` (close), `high_usd`, `low_usd`,
`liquidity_usd`, `present` (false = provider no longer lists the pair), `source` (dexscreener | gecko_15m |
legacy_snapshot).

### intel_wallet_perf_snapshots (UNIQUE chain + wallet + window_days + bucket)
Daily, from `wallet_trades` detected at or before the snapshot: `trades`, `closed_trades`, `wins`,
`realized_pnl_usd`, `stats`.

### intel_market_regime_snapshots (UNIQUE chain + bucket_start + method_version)
Per chain per 15 min: `regime` (risk_on: ≥60 % up and median > 0 · risk_off: ≤40 % up and median < 0 · neutral ·
unknown under 10 candidates), `median_change_h1`, `share_up_h1`, `total_volume_h1`, `n_candidates`.

### intel_strategy_versions, intel_backtest_runs, intel_backtest_trades
Runs record `run_id`, `strategy_id/version`, `feature_schema_version`, `dataset_version` (hash of input events),
`config` + `config_hash`, `seed`, `git_commit`, `assumptions`, `split`, period, counts, `metrics`, durations.
Trades record entry/exit time and price, `size_usd`, `filled_frac`, gross and net PnL, `costs`, `exit_reason`.

### intel_data_quality_events, intel_job_checkpoints
Quality kinds: missing_field, stale_field, duplicate, out_of_order, provider_error, rate_limited,
capture_dropped, coverage_gap, lookahead_blocked. Checkpoints: one row per job (cursor, state, requests used,
heartbeat).

## Storage estimate

These are **assumptions, not measurements**: confirm with the health page (`storage_rows`) after 24h on staging.

Assumptions: 60 s cycles (1,440/day), full capture every 5th cycle (288/day); ~300 candidates per cycle, ~200
with market data, ≤120 scored; ~150 tokens per hour at V1 score ≥ 50 (≈3,600 research events/day after the 1h
cooldown); ~50 V1 signals/day; ~800 newly tracked tokens/day, followed 7 days; shadow off. Row sizes include
indexes: observation ≈ 0.5 KB, snapshot ≈ 2 KB, event ≈ 0.6 KB, outcome ≈ 0.5 KB, price point ≈ 0.2 KB.

| Table | Rows/day | MB/day |
|---|---|---|
| candidate observations | ~86k | ~43 |
| feature snapshots | ~60k | ~120 |
| signal events | ~3.7k | ~2 |
| outcomes (9 horizons) | ~33k | ~16 |
| price observations (every pass <1h, 5 min <24h, 30 min to 7d) | ~500k | ~100 |
| regime, quality, wallets | <5k | <2 |
| **Total** | | **≈ 280 MB/day** |

| Horizon | Default retention (90 d high-volume, 365 d decisions and their paths) |
|---|---|
| 30 days | ≈ 8.5 GB |
| 90 days | ≈ 25 GB |
| 365 days | ≈ 60 GB (observations/snapshots capped at 90 d ≈ 15 GB; event snapshots kept ≈ 2 GB; events + outcomes ≈ 6.5 GB; price paths ≈ 36 GB) |

Lean profile (recommended for the VPS first): `INTEL_CAPTURE_EVERY_N_CYCLES=15`, `INTEL_RESEARCH_MIN_SCORE=60`,
`INTEL_RETENTION_DAYS=30`. Roughly a third of the volume: ≈ 3 GB at 30 days, ≈ 7 GB at 90 days, ≈ 20 GB at 365 days.
Price paths dominate a year; down-sampling points older than 7 days to 30-minute bars is the next lever (Phase 3).

## Measured storage (synthetic benchmark, 2026-12-02)

`backend/bench/intel_bench.py` on PostgreSQL 16 (CI): default profile ~207 KB per cycle (~298 MB/day at 60 s
cycles), lean profile ~124 KB (~178 MB/day), 413 bytes per price point with indexes. Synthetic workload of 300
candidates per cycle; real growth scales with the real candidate count and must be checked on staging. Details in
`TEST_REPORT.md`. Smart Money tables (`intel_sm_*`) are listed in `SMART_MONEY_V2.md`.
