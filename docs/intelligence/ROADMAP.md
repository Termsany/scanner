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

## Phase 3: Smart Money Intelligence V2 (recommended next)

Why next: smart money is 30 of V1's 100 points, and its current registry is built from tokens that later rallied,
which cannot be evaluated honestly without point-in-time data. V2 now records `smart_wallet_hits` per snapshot and
daily point-in-time wallet performance (`intel_wallet_perf_snapshots`).

Scope:
* Wallet-level outcome attribution: for each tracked wallet buy, measure the token's outcome with the same
  horizon engine (entry = wallet's detected time + latency), so wallet quality is measured, not inferred.
* Point-in-time wallet scores (decay, sample size, CI), versioned; registry changes recorded as events.
* Copy-latency study: return lost per second of delay after a wallet buy (the live copy trader's real edge).
* Cluster / sybil detection over funding sources; infrastructure wallet filtering.
* Shadow smart-money score next to V1's W1 component; compare by walk-forward on the same candidates.
* Exit before going live: one final test-split evaluation per config (already enforced).

## Later

* Down-sample price paths older than 7 days (storage), batch the backtest loader.
* Holder-distribution snapshots for tracked tokens (on-chain, budgeted RPC).
* Regime model v2 (SOL/ETH trend, total DEX volume) and per-regime thresholds — research only until validated.
* ML only after the baseline and Phase 3 have enough data, with the same split / purge / embargo discipline.
