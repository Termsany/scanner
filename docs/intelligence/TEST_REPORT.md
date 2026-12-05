# Test report (Intelligence V2)

## Phase 9 (operational readiness): 2026-12-03

| Run | Where | Result |
|---|---|---|
| Full backend suite | GitHub Actions, run 47008845811 (6aa43f5) | **823 passed, 21 skipped**, 0 failed |
| PostgreSQL 16 + Redis 7 (`tests/test_intel_pg.py`) | same run | **21 passed**, 0 skipped (incl. the real-Redis trim / outage test and the 13-path DB role denial) |
| Staging compose override (`staging-config` job) | same run | resolves; no live mode, no key, `balanced` profile, `cpus: 0.5`, loopback ports |
| Bandit (medium and high), pip-audit | same run | clean |
| Frontend build | same run | passed |
| Isolation benchmark, 5 runs × 3 profiles | runs 47006919800 and 47008845811 | scanner p95 target **FAIL** for every profile; all other targets PASS (RESOURCE_PROFILES.md) |
| Storage benchmark on PostgreSQL | runs 47008845811, 47010975809 | measured (STORAGE_BUDGET.md); exposed the retention defect below (0 → 41 of 48 deleted after the fix) |
| Final CI run (code) | run 47010975809 (72dbacd) | all 4 jobs green: backend **824 passed, 21 skipped**; PostgreSQL + Redis **21 passed**; staging-config, bandit, pip-audit, frontend pass |
| Full backend suite, local | Windows, SQLite, Python 3.12 | **823 passed, 21 skipped** (before the last retention test was added) |

New test files: `test_health_gates.py` (4), `test_readiness.py` (3), `test_timestamp_integrity.py` (4),
`test_resources.py` (7), `test_quote_client.py` (15), `test_queue_reliability.py` (9),
`test_research_security.py` (4), `test_storage_budget.py` (1); additions in `test_alpha_v2_engine.py`,
`test_intel_pg.py`, `test_intel_api.py`.

### Isolation benchmark, two independent 5-run CI jobs (median [min–max])

| Profile | Run 47006919800 | Run 47008845811 | Scanner p95 with research (ms) | p99 (ms) |
|---|---|---|---|---|
| in-process | 189.2 % | 179.5 % | 20.8 | 25.8 |
| `full` | 25.3 % [20.4–53.2] | 37.3 % [−0.6–41.9] | 10.5 / 9.2 | 19.8 / 20.7 |
| `balanced` | 44.6 % [13.5–47.5] | 28.6 % [25.5–33.3] | 10.4 / 9.1 | 13.0 / 11.1 |
| `lean` | 40.2 % [15.3–43.3] | 28.9 % [2.3–32.9] | 10.2 / 9.1 | 12.0 / 10.9 |

A third job (run 47010975809) was much noisier: full 2.6 % [−75.4–124.6], balanced 6.6 % [−35.0–741.3], lean
11.7 % [−29.0–82.9], with p99 up to 245 ms for every profile, which points at the shared runner itself. Its medians
are not evidence of a pass.

Target < 5 %: FAIL for all. The ranking of profiles swaps between the two jobs: on this runner the percentage is
noise around ~25–45 %; the p99 and event-loop lag improvements from `balanced` / `lean` repeat in both.

### Defects found and fixed in Phase 9 (all with tests)

| Defect | Fix |
|---|---|
| Ticks were used at `ts <= as_of` even when they arrived later (look-ahead) | `available_at` per tick; loader filters on it; legacy rows excluded and counted |
| A database outage dead-lettered good research messages after 5 retries | transient failures do not count, persist across restarts, back off |
| Stream entries trimmed while pending vanished without a trace | counted as lost and recorded as a `transport_gap` |
| Import cycle `early.models` ↔ `alpha.models` (`Price`) | `Price` moved to `app.intel.models` |
| Alpha V2 retention kept every linked evaluation for a year (~12 rows per sampled token-hour): storage unbounded by its setting | keep the first evaluation per population event plus episode / transition anchors; comparison counts one row per event |
| Storage benchmark: asyncpg cannot bind `pg_lsn` | bind as text |
| Docs called the CI runner "2 vCPU" without measuring | measured 4 vCPU / 16 GB; corrected |

**Local note.** One local full-suite run had a timing failure in
`test_graceful_shutdown_finishes_and_leaves_unprocessed_messages_pending` (heartbeat key TTL 150 ms expired under
load); the test's heartbeat interval was relaxed. It passes alone and in CI.

## Phase 7 & 8 (research worker, Alpha Scoring V2): 2026-12-03

| Run | Where | Result |
|---|---|---|
| Full backend suite | local, SQLite (Windows, Python 3.12) | **774 passed, 20 skipped**, 0 failed, in 646 s. The skips are the PostgreSQL/Redis tests, which need a server. |
| Full backend suite | GitHub Actions, run 46996397105 (5043b52) | **774 passed, 20 skipped** |
| PostgreSQL 16 + Redis 7 (`tests/test_intel_pg.py`) | GitHub Actions, same run | **20 passed**, 0 skipped. Includes the Alpha V2 schema and precision test, the concurrent-engine and reproducibility test, and the worker pause/resume test. |
| Bandit (medium and high) | local and CI | clean |
| pip-audit | CI | passed |
| Frontend build (Alpha V2 tab) | CI; local `tsc --noEmit` | passed |
| Isolation benchmark (3 runs) | GitHub Actions, same run | 7 of 8 targets met. Scanner p95 degradation **FAIL**: 36 % against a < 5 % target (in-process: 173.9 %). See PERFORMANCE_OPTIMIZATION.md. |

All three CI jobs (backend, intel-integration, frontend) are green on 5043b52.

**Earlier failure.** CI run 46959622293 (12931f9, Phase 7) failed the backend job. Bandit B108 flagged the
hard-coded `/tmp` heartbeat path. Fixed in 30dfa6c: the default comes from `tempfile.gettempdir()`, and the file is
written atomically and never through a symlink. The test is
`test_health_file_write_is_atomic_and_does_not_follow_a_symlink`.

**Local note.** On this Windows machine, Application Control sometimes blocks a native DLL (`_bitarray`) that
`test_eth_trader` needs. That is the environment, not the code: the test passes in CI.

### Defects found by the Phase 8 audit (all fixed, with tests)

| Defect | Fix |
|---|---|
| Infinity reached the smart-money score, qualified buyers, net flow and the explanation | Values are read from sanitised features. `features.num` rejects NaN, Infinity and bool. |
| A future timestamp clamped to age 0 made evidence look fresh | It is now invalid input: a data-gate failure (`DATA_INVALID_*`), never fresher. |
| `execution.on_curve` checked `"bonding_curve"`; the status is `"bonding"` | Corrected: the curve path was never used before. |
| A far-extended token with an unknown phase came out as INSUFFICIENT_DATA instead of TOO_LATE | `classify` decides lateness before "phase unknown". |
| Realised volatility dropped unsorted points | It sorts and is bounded by `until`. |
| A correlated-group combination dropped tied values | A `ranked` combination: `min(top, 0.75·top + 0.25·mean(others))`. |
| A token could re-signal on the evidence that ended its previous episode | Freshness is STALE unless the evidence is newer than the episode's end. |
| The prior episode's status was read as of now, not as of `as_of` | It is rebuilt from the transitions at or before `as_of`. |
| No configuration validation (a zero weight sum gives a division by zero) | `config.validate`, and position sizes are part of the hash. |
| `price_usd` / `liquidity_usd` columns too narrow for pump.fun prices | NUMERIC(60,40) and NUMERIC(28,8); covered by the PostgreSQL precision test. |
| `Av2Signal(` matched the isolation test's ban on creating trading `Signal(` rows | Renamed to `Av2Episode` instead of weakening the test. |

### Coverage of the brief's test list (Phase 7 and 8)

| Area | Tests |
|---|---|
| Point-in-time correctness, future data, NaN/Infinity, duplicates | `tests/test_alpha_v2.py` (adversarial-input and look-ahead tests) |
| Entry timing, freshness, re-signal, expiry | `tests/test_alpha_v2.py` (timing and lifecycle tests) |
| Gates order, unknown security never a candidate, ablations | `tests/test_alpha_v2.py` (gate tests) |
| Engine idempotency, duplicates, restart, concurrency, reproduction | `tests/test_alpha_v2_engine.py` (13), `test_pg_alpha_v2_engine_idempotent_concurrent_and_reproducible` |
| Shadow events, sampling weights, retention | `tests/test_alpha_v2_engine.py` |
| Worker bus, dead letters, claim, gaps, throttling, pause/resume, health | `tests/test_research_worker.py`, `test_pg_redis_alpha_v2_job_in_the_worker_pauses_and_resumes` |
| Feature-flag validation | `test_flag_warnings_name_missing_inputs_and_switch_nothing` |
| API authorization (401 / 403 without MFA / 200) and labels | `tests/test_intel_api.py` (the Alpha V2 paths) |
| No path to trading | `tests/test_intel_isolation.py`, which now scans `research_alpha.py` too |
| Least-privilege role on the Alpha V2 tables | `test_intel_pg.py` role test |

### Not covered

* Nothing ran on production data, so there is no statistical result: [SCORING_VALIDATION.md](SCORING_VALIDATION.md).
* The isolation numbers are synthetic, from a shared 4-vCPU runner (corrected in Phase 9; first written as 2 vCPU). Staging must measure the VPS.
* There is no browser test of the Alpha V2 tab; only the build and type-check.

## Phase 5 & 6 (Early Discovery + Anti-Manipulation): 2026-12-02

| Run | Where | Result |
|---|---|---|
| Full backend suite | local, SQLite (Windows, Python 3.12.10) | **626 passed, 14 skipped** (PostgreSQL/Redis tests skip without a server) in 799 s |
| Early discovery tests (`tests/test_early_discovery.py`) | local | **32 passed** |
| PostgreSQL 16 + Redis 7 (`tests/test_intel_pg.py`, 14 tests) | GitHub Actions | **14 passed** (run 46934457221, 5d21cb4; all three CI jobs green) |
| Frontend build (Early discovery tab) | local and CI | **passed** |

CI run 46933981348 (254cc1e) failed one PostgreSQL test. `price_native` was NUMERIC(38,18), which keeps only about
10 significant digits of a 1e-7 SOL price; SQLite stores text and showed nothing. The fix (5d21cb4) makes tick and
bar prices NUMERIC(60,40).

The Phase 5 work also found a Phase 3/4 bug: `record_sol_price` used an ON CONFLICT target that matched no unique
constraint, so every SOL price insert failed. Fixed in 1f073ec; the test is `test_sol_price_points_are_stored_once`.

Coverage of the brief's §22 list:

| Area | Tests |
|---|---|
| Stream reconnects, restarts, overflow | `test_reconnects_restarts_overflow_and_tick_budget_become_gap_rows` |
| Duplicates and out-of-order events | `test_duplicates_are_stored_once_and_out_of_order_items_keep_their_times` |
| Finality | `test_confirmed_source_upgrades_provisional_events_of_the_same_transaction` |
| Discovery latency | `test_latency_compares_sources_on_the_same_tokens_and_never_guesses_block_time` |
| First buyers, point in time | `test_first_buyers_are_judged_with_wallet_state_at_launch`, `test_first_buyers_count_cluster_entities_developer_links_and_early_sells` |
| Tick precision and missing SOL price | `test_curve_state_is_parsed_exactly_and_missing_sol_price_stays_null`, `test_pg_early_discovery_engine_and_exact_tick_units` |
| Tick quality, bars, retention, 1–20 s copy delays | `test_stale_and_abnormal_ticks_are_flagged_not_used`, `test_bars_keep_ohlc_and_flow`, `test_tick_retention_downsamples_before_deleting`, `test_stream_ticks_make_short_copy_delays_measurable` |
| Wash trading, and arbitrage / frequency false positives | `test_wash_trading_inside_a_cluster_is_flagged_and_organic_volume_is_lower`, `test_arbitrage_and_frequency_alone_are_not_wash_trading` |
| Bundle suspicion, independent concentration | `test_bundle_needs_funding_links_and_timing_alone_is_low`, `test_concentration_is_cluster_adjusted` |
| Deployer leakage, no-history fairness | `test_deployer_history_never_uses_outcomes_learned_later`, `test_new_deployer_is_not_penalised_for_no_history`, `test_outcomes_are_stamped_when_sirb_learns_them` |
| Liquidity removal vs migration | `test_graduation_migration_is_not_a_liquidity_removal` |
| Missing data | `test_scores_treat_missing_data_as_unknown_not_safe`, `test_momentum_respects_source_resolution_and_gaps`, `test_lifecycle_uses_only_present_evidence` |
| Provider budgets | `test_block_time_lookups_respect_the_budget_and_breaker`, `test_redis_early_block_time_lookups_share_the_research_budget` |
| Contention | `tests/test_intel_perf.py` (5), plus the PG pool-limit and short-batch tests; benchmark below |
| Shadow isolation | `test_engine_pass_writes_shadow_rows_only` (no `signals` row), `test_v1_feeds_do_not_import_research_code`, `test_intel_isolation.py`, `test_flags_default_off` |
| API authorization | `test_intel_api.py`: 8 new endpoints, 401 / 403 without 2FA / 200 with 2FA, no-store, strict query bounds |
| Validation | `test_validation_reports_insufficient_instead_of_inventing_results`, `test_validation_loads_shadow_events_with_their_outcomes` |

### Contention benchmark (synthetic; see PERFORMANCE_OPTIMIZATION.md)

PostgreSQL in CI, median of 3 runs. Before = 3e2105d; after = process offload.

| Metric | Before | After |
|---|---|---|
| Scanner p95 under research load | 88.8 ms | 46.4 ms |
| Event-loop lag p99 | 108 ms | 13 ms |
| Smart Money pass | 12.8 s | 4.8 s |

Other figures: hand-over p95 43 µs; heap flat (25 → 26 KB).

Early engine on local SQLite (200 tokens, 12,200 stream items), not a production measurement:

* pass 15 s: ingest 4.0 s, evaluate 8.7 s;
* event-loop lag p99 2.8 ms, max 158 ms after chunked normalization (356 ms before).

Early engine on PostgreSQL CI (run 46934457221, same synthetic stream):

* pass 3.7 s: ingest 1.2 s, evaluate 1.7 s; 200 tokens evaluated, no step errors;
* scanner cycle p95 37 ms during the pass, with 0 scanner errors;
* event-loop lag p99 31 ms, max 73 ms.

This run's idle baseline was noisy (p95 71 ms, single run), so no degradation percentage is claimed for it.

A second run of the before/after comparison (46934457221, median of 3): scanner p95 under load 44.8 → 20.2 ms,
event-loop lag p99 110 → 11 ms, Smart Money pass 13.4 → 4.4 s. Runner noise between runs is large, but the
direction is the same in both.

## Phase 3 & 4 (Smart Money V2) — 2026-12-02

| Run | Where | Result |
|---|---|---|
| Full backend suite | local, SQLite | **588 passed, 10 skipped** (the 10 PostgreSQL/Redis tests skip without a server) in 503 s |
| PostgreSQL 16 + Redis 7 integration (`tests/test_intel_pg.py`) | GitHub Actions service containers, run 46894324925 | **10 passed** in 7.7 s |
| Frontend build (Smart Money tab) | local and CI | **passed** |

The first CI run (46893748407) failed one PostgreSQL test: the wallet-metrics `bucket` (an ISO timestamp, 25
characters) did not fit `VARCHAR(20)`. SQLite does not enforce lengths, so only real PostgreSQL showed it. Fixed
in e02a272 (bucket is now `YYYY-MM-DDTHH`).

New tests (51): `test_sm_reconstruct.py` (10), `test_sm_registry.py` (8), `test_sm_scoring.py` (8),
`test_sm_graph.py` (9), `test_sm_engine.py` (6), `test_intel_pg.py` (10), plus Smart Money endpoints in
`test_intel_api.py` (401 / 403 without 2FA / 200 with 2FA, own wallets never returned).

PostgreSQL/Redis coverage: `insert_ignore` counts on 1,300 rows; 8 concurrent writers with overlapping keys (no
duplicate, no error); rollback and savepoint; `FOR UPDATE SKIP LOCKED` and the job lease (exactly one of 8
contenders wins); `NUMERIC(78,0)` and Decimal precision exact; additive migration of a populated pre-V2 database
(old rows intact, new tables and columns added, run twice); retention keeps referenced rows; capture and the
Smart Money engine end to end on PostgreSQL; shared Redis budget across two clients; Gecko budget window.

### Synthetic benchmark (`backend/bench/intel_bench.py`) — NOT production numbers

Workload: 60 synthetic cycles of 300 candidates (pool of 1,500 recurring tokens), 200 with market data, 120
scored; 30 synthetic wallets × 30 round trips. GitHub runner (4 vCPU, measured in Phase 9; first written as 2 vCPU) with PostgreSQL 16 in a container; local
Windows laptop with SQLite.

| Measure | PostgreSQL (CI) | SQLite (local) |
|---|---|---|
| In-cycle hand-over, capture off / on (p50) | 0.1 µs / 40 µs (p95 56 µs) | 0.2 µs / 27 µs (p95 86 µs) |
| Background write, full cycle p50 / p95 | 250 / 304 ms | 394 / 532 ms |
| Background write, light cycle p50 / p95 | 72 / 111 ms | 130 / 208 ms |
| Storage per cycle, default profile | 207 KB → ~298 MB/day at 60 s cycles | 317 KB → ~456 MB/day |
| Storage per cycle, lean profile | 124 KB → ~178 MB/day | 183 KB → ~264 MB/day |
| Bytes per price point (with indexes) | 413 | 360 |
| Scanner-like DB op p50 / p95, intel idle | 2.3 / 3.6 ms | 14.8 / 17.3 ms |
| Same, while capture writes + an SM pass run | 4.7 / **100 ms** | 15.0 / **461 ms** (1 "database is locked") |
| One Smart Money engine pass | 12.4 s | 41.9 s |

Reading: the scanner itself pays only the hand-over (tens of µs); writes happen in the background. But on the
same database, intel writes raise the p95 of other queries (100 ms on PostgreSQL in this test, worse on SQLite's
single writer). `INTEL_MAX_DB_SESSIONS` (2) bounds it; staging must confirm `scanner_runs` cycle time before
production. Storage on the default profile is close to the earlier 280 MB/day estimate; the lean profile cuts
it by about 40 %, not more, because research events and light-cycle observations still dominate. Real candidate
counts per cycle on production are unknown here, so the MB/day figures scale with them.

Date: 2026-12-02. Branch `feature/alpha-intelligence-v2`. Windows, Python 3.12.10, shared venv
(`C:/venvs/alpha`, still cryptography 46; requirements pin >= 50).

## Results (real runs)

| Run | Command | Result |
|---|---|---|
| Full backend suite | `python -m pytest -q tests` (from `backend`) | **547 passed** in 478 s, 0 failed |
| Intelligence tests only | `python -m pytest -q tests/test_intel_*.py` | **59 passed** in 26 s |
| Frontend build | `npm ci && npm run build` (Next.js 16.4.6, TypeScript check included) | **passed**, `/research` prerendered |
| End-to-end CLI smoke | `backfill-legacy`, `coverage`, `baseline`, `backtest`, `health` on a scratch copy of the dev DB (pre-V2 schema) | all ran; numbers in BASELINE_REPORT.md |

An earlier full run had 1 failure: the docs test ran before this folder existed. It passes now.
The suite was 488 tests before V2; 59 are new.

## Coverage of the brief's test list

| Brief item | Tests |
|---|---|
| Integrity | `test_intel_capture.py::test_every_candidate_is_recorded_rejected_ones_included`, `test_missing_values_stay_unknown_and_are_listed`, `test_stale_security_is_flagged`, `test_filter_reason_matches_passes_filters` |
| Idempotency | `test_capture_is_idempotent_and_counts_duplicates`, `test_intel_lookahead.py::test_legacy_import_is_point_in_time_idempotent_and_resumable`, `test_wallet_snapshots_are_point_in_time_and_idempotent`, `test_intel_storage.py::test_unique_constraints_reject_duplicates` |
| Look-ahead | `test_security_fetched_later_pushes_availability_later`, `test_backtest_loader_blocks_lookahead_and_keeps_dead_tokens`, legacy import (later audit refused), `test_entry_fills_after_latency_never_at_the_signal_price` |
| Survivorship | `test_dead_token_is_a_total_loss_not_dropped`, `test_event_completes_with_every_horizon_and_a_dead_token_stays_in`, loader keeps data-less tokens |
| Outcome ordering | `test_target_before_stop_and_stop_before_target`, `test_same_candle_or_after_a_gap_is_ambiguous`, `test_missing_data_is_never_a_success`, `test_same_candle_tp_and_sl_counts_as_stop` |
| Lifecycle | `test_lifecycle_transitions_are_enforced`, `test_fully_observed_event_completes`, `test_event_without_any_data_ends_data_unavailable` |
| Costs | `test_costs_make_net_worse_than_gross_and_are_reported_separately`, `test_price_impact_and_partial_fill_on_thin_liquidity`, `test_failed_transactions_are_seeded_and_cost_fees` |
| Portfolio limits | `test_portfolio_limits` (max positions, exposure, daily loss, duplicates), `test_entry_rules_and_hard_fail` |
| Determinism | `test_runs_are_deterministic_and_dataset_versioned` (input order, seed, config hash, sensitivity monotone) |
| Walk-forward / splits | `test_intel_stats.py::test_walk_forward_purges_and_embargoes`, `test_chronological_split_with_embargo`, `test_test_split_is_locked_to_one_final_evaluation` |
| Statistics | CIs, classification validity without negatives, AUC/Spearman, portfolio metrics |
| Shadow isolation | `test_intel_isolation.py` (static import/table checks both ways, scanner hand-over only when enabled, shadow never a `signals` row, broken scorer contained) |
| API authorization | `test_intel_api.py::test_research_endpoints_need_an_admin_with_a_second_factor` (401 anonymous / user, 403 admin without 2FA even with old password, 200 with 2FA, no-store) |
| Request validation / bounded jobs | `test_backtest_requests_are_strict_and_run_in_the_background` (NaN/Infinity/out-of-range/unknown stream → 422, background run done, test split 409) |
| Migrations | `test_migration_is_additive_on_an_existing_database`, `test_decimal_columns_are_exact_and_base_units_whole` |
| Backfill | `test_gecko_backfill_budget_backoff_and_resume`, `test_request_budget_and_backoff` |
| Scanner not slowed | `test_dispatcher_is_off_by_default_and_never_blocks`, `test_dispatcher_writes_everything_every_nth_cycle` |

## Not covered by tests

* PostgreSQL: now covered by `test_intel_pg.py` in CI (Phase 3/4). The rest of the suite still runs on SQLite.
* Real provider calls (DexScreener, GeckoTerminal): mocked or injected; budgets tested with fake clocks.
* Load: only the synthetic benchmark above; the real scanner cycle time with capture and Smart Money on must be
  measured on staging (`scanner_runs`).
* Smart Money on real chain data: on-chain sync is tested with recorded-shape fixtures, not a live RPC.
