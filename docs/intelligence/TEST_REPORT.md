# Test report (Intelligence V2)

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
scored; 30 synthetic wallets × 30 round trips. GitHub runner (2 vCPU) with PostgreSQL 16 in a container; local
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
