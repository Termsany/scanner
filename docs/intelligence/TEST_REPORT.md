# Test report (Intelligence V2)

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

* PostgreSQL itself: tests run on SQLite. The upsert path has a PostgreSQL branch (`ON CONFLICT DO NOTHING`) that
  was not run here; run the intel tests against a Postgres `DATABASE_URL` on staging before enabling.
* Real provider calls (DexScreener, GeckoTerminal): mocked or injected; budgets tested with fake clocks.
* Load: the scanner's cycle time with capture on was not measured; measure it on staging (`scanner_runs`).
