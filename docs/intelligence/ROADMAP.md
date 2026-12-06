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

## Phase 7: research worker process (done on this branch, off until staging)

* All research runs in the `intel-worker` service: its own process, event loop and database pool, fed through
  bounded Redis Streams with consumer groups, a dead-letter stream, gap detection, leases, throttling,
  pause/resume and health checks. It holds no trading secret and uses a least-privilege database role.
  See [RESEARCH_WORKER.md](RESEARCH_WORKER.md).
* Isolation is measured by `bench/isolation_bench.py` in CI, with explicit PASS / FAIL against the unchanged
  targets ([PERFORMANCE_OPTIMIZATION.md](PERFORMANCE_OPTIMIZATION.md)).

## Phase 8: Entry Timing Intelligence and Alpha Scoring V2 (implemented, EXPERIMENTAL, off, not validated)

* Built: separate dimensions (opportunity, smart money, entry timing, market phase, execution, risk, data
  confidence, regime); ordered decision gates with ablations; deterministic explanations; versioned,
  content-hashed configurations; immutable input snapshots with reproduction; an episode lifecycle; shadow outcome
  events with weighted sampling; the V1 vs V2 comparison with matched coverage and clustered bootstrap; an admin
  API and a dashboard tab.
  - [ALPHA_SCORING_V2.md](ALPHA_SCORING_V2.md), [ENTRY_TIMING.md](ENTRY_TIMING.md),
    [MARKET_PHASES.md](MARKET_PHASES.md), [DECISION_GATES.md](DECISION_GATES.md),
    [SIGNAL_EXPLAINABILITY.md](SIGNAL_EXPLAINABILITY.md), [MARKET_REGIMES.md](MARKET_REGIMES.md),
    [SCORING_VALIDATION.md](SCORING_VALIDATION.md).
* **Not done:**
  - no production run, so no outcome data and no statistical result;
  - weights are priors, not fitted;
  - no read-only quote client in the worker;
  - tick ingestion time is assumed to equal the tick time.
* **Next, in order:**
  1. Run [STAGING_CHECKLIST.md](STAGING_CHECKLIST.md).
  2. Turn on capture, outcomes, then Alpha V2 in production (shadow only), with the owner's approval.
  3. Collect enough independent outcomes per arm for a first development comparison (revised in Phase 9 to
     ≥ 700 independent tokens per arm; see [VALIDATION_PROTOCOL.md](VALIDATION_PROTOCOL.md)).
  4. Confirm once on the final test split.
  5. Write up the result for review.

## Phase 9: Operational readiness (implemented, nothing deployed)

* Built: research worker resource profiles (CPU budget, nice, validated affinity, memory soft limit) benchmarked
  per profile; a read-only Jupiter quote client wired into execution feasibility (`av2-prior-2`); separate tick
  times with `available_at` and leakage tests; queue fixes (DB outage, trimmed pending entries); compact snapshot
  encoding, batched retention and a PostgreSQL storage benchmark; research-only health gates; a sample-size review
  with design effect; an ML readiness report (NOT_READY); a staging compose override checked in CI; a read-only
  review of PR #2.
  - [OPERATIONAL_READINESS.md](OPERATIONAL_READINESS.md) (activation stages A–H, GO / NO-GO),
    [RESOURCE_PROFILES.md](RESOURCE_PROFILES.md), [QUEUE_RELIABILITY.md](QUEUE_RELIABILITY.md),
    [QUOTE_CLIENT.md](QUOTE_CLIENT.md), [TIMESTAMP_INTEGRITY.md](TIMESTAMP_INTEGRITY.md),
    [STORAGE_BUDGET.md](STORAGE_BUDGET.md), [VALIDATION_PROTOCOL.md](VALIDATION_PROTOCOL.md),
    [ML_READINESS.md](ML_READINESS.md), [STAGING_CHECKLIST.md](STAGING_CHECKLIST.md).
* **Not done:** the < 5 % scanner p95 target is not shown on representative hardware (staging must measure it);
  no staging or production run; worker CPU-share metric; DLQ replay command; bar-level `available_at`.
* **Next, in order:** merge PR #2 (owner), review and merge this branch (owner), Stages A–H.

## Single-VPS research stack (implemented on `feature/intel-single-vps`, not deployed)

* Built: an isolated research compose project on the production host:
  - its own PostgreSQL, Redis, networks, volumes and secrets; no ports, no Docker socket, read-only roots, no swap;
  - per-container limits plus a 0.75 vCPU / 1,280 MB slice;
  - a research guard (host PSI, production telemetry from a read-only file, storage, queues, quotas) with
    hysteresis, cooldowns, flapping hold and fail-safe PAUSE;
  - profiles OFF (default), MINIMAL, BALANCED and EXTENDED, with workload priorities and every skip recorded;
  - a one-way hand-over relay; static provider allocations with circuit breakers;
  - outcome absence confirmation (missing data is never a negative outcome);
  - a preflight, a smoke test with protection drills, and a 2-vCPU-pinned benchmark with interleaved blocks,
    all in CI.
  - [SINGLE_VPS_ARCHITECTURE.md](SINGLE_VPS_ARCHITECTURE.md),
    [SINGLE_VPS_RESOURCE_BUDGET.md](SINGLE_VPS_RESOURCE_BUDGET.md),
    [SINGLE_VPS_DEPLOYMENT_RUNBOOK.md](SINGLE_VPS_DEPLOYMENT_RUNBOOK.md),
    [SINGLE_VPS_PERFORMANCE_REPORT.md](SINGLE_VPS_PERFORMANCE_REPORT.md),
    [SINGLE_VPS_ROLLBACK_PLAN.md](SINGLE_VPS_ROLLBACK_PLAN.md), [PROVIDER_BUDGETS.md](PROVIDER_BUDGETS.md).
* **Decision:** no second scanner. Research is fed by a read-only hand-over from production (Stage D, a
  production change, proposal only).
* **Not done:**
  - nothing on the VPS;
  - the exporter and the hand-over are production-side proposals;
  - Smart Money and early-discovery table sizes are estimates;
  - the ≤ 5 % scanner p95 gate is not robustly shown on CI runners: at about 12× production's capture rate the gated
    figure passes (4.1 % MINIMAL, 2.2 % BALANCED) but the per-block figures are 6–10 %; under 240× bursts it fails
    (about 65 %). A blocker for Stage D, not for Stages A–C (see the performance report);
  - EXTENDED does not fit the 5 GB budget.
* **Next, in order:** owner review → Stage A approval → Stages A–G, one approval each
  ([SINGLE_VPS_DEPLOYMENT_RUNBOOK.md](SINGLE_VPS_DEPLOYMENT_RUNBOOK.md)).

## V1 vs Alpha V2 shadow paper portfolios (implemented on `feature/v1v2-paper-shadow`, not deployed)

* Frozen experiment `v1v2-paper-001`: two $1,000 virtual portfolios ($50 positions, 5 at most, Solana, identical
  exits and costs) replaying V1 signals and Alpha V2 shadow candidates on observed prices; daily report from the
  CLI (`paper-compare`). No comparative claim below 330 independent outcomes per arm and 7 days.
* Profile `balanced_v2` (BALANCED + bounded Alpha V2, shorter retention, below SHED). Partial until Smart Money V2
  gets an input in the research stack (tracker-trade hand-over or approved RPC sync).
* [V1_V2_PAPER_SHADOW.md](V1_V2_PAPER_SHADOW.md).

## Phase 10 candidates

**Started 2026-12-06 on `feature/alpha-ml-v3`: offline ML scaffolding (ML_V3.md).** It covers the point-in-time
dataset, leakage refusal, walk-forward with purge and embargo, CPU models, a registry that cannot promote, and
offline training on Windows. No model has been trained: readiness is NOT_READY.

* Weights fitted on walk-forward development folds with purge and embargo, only after enough outcomes
  (ML_READINESS.md).
* Regime-specific thresholds, only after per-regime results hold on held-out data.
* Remove the `solders` import chain from the research worker; egress allow-list for the worker container.

## Later

* Down-sample price paths older than 7 days (storage), batch the backtest loader.
* Holder-distribution snapshots for tracked tokens (on-chain, budgeted RPC).
* Regime model v2 (SOL/ETH trend, total DEX volume) and per-regime thresholds — research only until validated.
* ML only after the baseline and Phase 3 have enough data, with the same split / purge / embargo discipline.
