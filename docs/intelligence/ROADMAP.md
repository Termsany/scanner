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

## Phase 5 & 6: Early Discovery and Anti-Manipulation (done on this branch, shadow, off)

* DB contention fixed and measured: own research pool, short transactions, batching, event-loop pacing, CPU in a
  worker process. Scanner p95 under load 88.8 → 46.4 ms; event-loop lag p99 108 → 13 ms
  (`PERFORMANCE_OPTIMIZATION.md`). The p95 targets are not met yet; the remaining step is a separate research
  worker process.
* Read-only tap on existing streams; normalized events; latency; ticks with retention and bars; momentum;
  lifecycle; first buyers; manipulation indicators; deployer reputation; early and risk scores; shadow signals;
  validation; dashboard tab. See `EARLY_DISCOVERY.md`, `TICK_DATA.md`, `ANTI_MANIPULATION.md`,
  `DEPLOYER_REPUTATION.md`.

Turn-on order:

1. Staging: `INTEL_DISCOVERY_ENABLED=true`, with the curve engine running, for 24 h. Check tap drops, gaps,
   `scanner_runs` cycle time and live-order latency.
2. Then `INTEL_EARLY_ENABLED=true`. Watch `/api/research/early/db` step timings.
3. Let shadow signals and near-misses collect outcomes until the validation groups reach 30.

No accuracy claim until then.

## Phase 7: Entry Timing Intelligence and Alpha Scoring V2 (recommended next)

Why: early discovery tells *what* and *how early*; the copy-latency and tick data tell *how much edge decays per
second*. The next step is *when* to enter, and a scoring model that combines the validated parts.

* **Entry timing:**
  - entry windows from tick paths: first pullback after an accumulation burst, curve-progress bands, post-graduation
    re-entry;
  - each window measured with copy costs at 1–20 s.
* **Alpha Scoring V2:**
  - a versioned research score from the V1 components, SM V2, the early score and the risk score;
  - weights fitted only on walk-forward training folds, with purging, embargo and ablation;
  - compared with V1 on identical candidates.
* **Infrastructure:**
  - move research to its own worker process (Redis stream for the tap) to meet the contention targets;
  - add holder snapshots if a budgeted provider becomes available.
* **Discipline:** shadow first; nothing reaches live trading without a reviewed, statistically defensible result
  and explicit approval.

## Later

* Down-sample price paths older than 7 days (storage), batch the backtest loader.
* Holder-distribution snapshots for tracked tokens (on-chain, budgeted RPC).
* Regime model v2 (SOL/ETH trend, total DEX volume) and per-regime thresholds — research only until validated.
* ML only after the baseline and Phase 3 have enough data, with the same split / purge / embargo discipline.
