# Roadmap

## Done (Phase 1 and 2, this branch)

Historical data engine, additive storage, signal lifecycle and outcomes, resumable backfill, deterministic
backtester with a realistic execution model, statistics with bias controls, V1 baseline report pipeline, feature
research framework, admin-only research API and dashboard, shadow mode, monitoring, retention. All flags off.

## Before turning anything on

1. Review and merge PR #2 (security) first; this branch builds on it.
2. Staging: `INTEL_CAPTURE_ENABLED=true` with the lean profile for 24h. Check health: storage growth vs the
   estimate, `captures_dropped_24h` = 0, scanner cycle time unchanged (`scanner_runs`), missing-feature rate.
3. Then `INTEL_OUTCOMES_ENABLED=true`; watch `outcome_backlog.overdue` and DexScreener 429s.
4. Production with the same steps. Run `backfill-legacy` once, then `backfill-candles` in small budgets.

## Phase 3 & 4: Smart Money Intelligence V2 (done on this branch, shadow, off)

Point-in-time versioned wallet registry (8 states), outcome-blind discovery, exact trade reconstruction,
wallet metrics and scoring V2 with shrinkage and decay, classification with evidence, copy-latency research,
relationship graph and explainable clustering, insider indicators, accumulation and SM Score V2 next to V1's
component, wallet outcome attribution, validation framework, provider budgets, dashboard tab, PostgreSQL/Redis CI.
See `SMART_MONEY_V2.md`. No accuracy claim yet: it needs data collected with it switched on.

Turn-on order: staging `INTEL_SM_ENABLED=true` (no RPC) → check scanner cycle time and health → only then
`INTEL_SM_SYNC_ENABLED=true` with the default budgets → let validation groups reach their minimum sizes.

## Phase 5: Early Discovery and Anti-Manipulation Intelligence (recommended next)

Why: Smart Money V2 can only rank wallets that already traded; the copy-latency study shows how much edge is lost
to delay, so the next gain is seeing good tokens earlier and avoiding manufactured ones.

Scope:
* Early discovery: new-pool and first-trade streams (budgeted), time-to-first-detection as a measured metric,
  the first N buyers' quality from the V2 registry as a feature.
* Anti-manipulation: wash-trading and self-trading detection from the wallet graph, bundled launches (same-slot
  buys from one funder), sniper concentration, fake volume vs. unique-wallet volume, liquidity pull patterns.
* Deployer and funding-source reputation over time (point-in-time), extending the insider indicators.
* Tick-level (on-chain swap) price paths for the first minutes, so 1–20 s copy delays become measurable.
* Same discipline: shadow first, versioned, chronological validation, no claim without CIs.

## Later

* Down-sample price paths older than 7 days (storage), batch the backtest loader.
* Holder-distribution snapshots for tracked tokens (on-chain, budgeted RPC).
* Regime model v2 (SOL/ETH trend, total DEX volume) and per-regime thresholds — research only until validated.
* ML only after the baseline and Phase 3 have enough data, with the same split / purge / embargo discipline.
