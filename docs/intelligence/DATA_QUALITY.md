# Data quality (Intelligence V2)

## Rules enforced in code (each has a test)

| Rule | Where | Test |
|---|---|---|
| Unknown stays unknown (None), listed in `missing_fields`; NaN becomes unknown | `features.build_features` | `test_missing_values_stay_unknown_and_are_listed` |
| Stale values kept but flagged with their fetch time | `features.build_features` | `test_stale_security_is_flagged` |
| No look-ahead: `available_at` = latest input time; loaders drop features with `available_at > t` | `features`, `runner.load_events`, `report.load_rows` | `test_security_fetched_later_pushes_availability_later`, `test_backtest_loader_blocks_lookahead_and_keeps_dead_tokens` |
| Latest-only security audit never used for an earlier score | `backfill.legacy_snapshot` | `test_legacy_import_is_point_in_time_idempotent_and_resumable` |
| Idempotent ingestion (unique keys + ON CONFLICT DO NOTHING), duplicates counted | `store.insert_ignore`, `capture.write_capture` | `test_capture_is_idempotent_and_counts_duplicates` |
| Out-of-order cycles accepted at their own time | `capture.write_capture` | `test_research_events_are_suppressed_within_the_cooldown_and_out_of_order_cycles_are_fine` |
| Duplicate suppression (one event per strategy/token/cooldown) | `capture` | same |
| Missing outcome data never a success; nothing-hit with gaps is `unknown` | `outcomes.compute_horizon` | `test_missing_data_is_never_a_success` |
| Dead tokens kept as −100 % and rug | `outcomes`, `backtest` | `test_dead_token_is_a_total_loss_not_dropped`, `test_trailing_stop_and_dead_token` |
| Target/stop order unknown → `ambiguous` | `outcomes.first_hits` | `test_same_candle_or_after_a_gap_is_ambiguous` |
| Wallet snapshots only from trades known then | `wallets.wallet_rows` | `test_wallet_snapshots_are_point_in_time_and_idempotent` |
| Negative token age (future creation time) → unknown | `features` | `test_negative_token_age_is_unknown` |
| Smart Money registry never backdated (`effective_at >= evidence_until`) | `sm.registry.event_row` | `test_events_are_never_backdated_before_their_evidence`, `test_registry_at_never_uses_a_later_promotion` |
| Outcome-conditioned (V1) wallets only score on trades after discovery | `sm.discovery`, `sm.engine` | `test_discover_includes_losers_excludes_own_wallets_and_marks_v1_wallets` |
| Exact units: token base units, lamports, Decimal; transfers and airdrops are unknown cost, never profit | `sm.reconstruct` | `test_transferred_tokens_are_never_zero_cost_profit`, `test_airdrop_unsigned_and_sale_beyond_history_are_unknown_cost` |
| Graph and clusters only use relationships known at `t` | `sm.graph`, `sm.cluster` | `test_historical_graph_never_uses_later_relationships` |
| Copy delays the price data cannot resolve are `unavailable`, never interpolated | `sm.copyability` | `test_minute_candles_never_answer_second_level_delays` |
| String lengths enforced on PostgreSQL (SQLite does not) | CI `intel-integration` job | `test_pg_capture_and_smart_money_engine` |
| Discovery events and ticks idempotent across restarts; duplicates counted | `early.ingest` | `test_duplicates_are_stored_once_and_out_of_order_items_keep_their_times` |
| Provisional (processed / provider) events upgraded by a confirmed source for the same transaction | `early.ingest.write` | `test_confirmed_source_upgrades_provisional_events_of_the_same_transaction` |
| Disconnects, tap overflow, restarts and tick-budget overflow become gap rows, never silence | `early.ingest.gaps` | `test_reconnects_restarts_overflow_and_tick_budget_become_gap_rows` |
| Block time never guessed: receipt-time events are "not measurable" for source delay | `early.latency` | `test_latency_compares_sources_on_the_same_tokens_and_never_guesses_block_time` |
| Exact u64 reserves and Decimal prices; missing SOL/USD leaves price_usd NULL with a flag | `early.normalize` | `test_curve_state_is_parsed_exactly_and_missing_sol_price_stays_null`, `test_pg_early_discovery_engine_and_exact_tick_units` |
| Stale (lower slot) and abnormal (20×) ticks kept but excluded | `early.ticks` | `test_stale_and_abnormal_ticks_are_flagged_not_used` |
| Momentum windows only from sources fine enough; gaps make a window unavailable; holder growth unavailable | `early.momentum` | `test_momentum_respects_source_resolution_and_gaps` |
| First buyers judged with wallet state as of launch | `early.first_buyers`, `early.engine._wallet_views` | `test_first_buyers_are_judged_with_wallet_state_at_launch` |
| Deployer history only from outcomes known before the launch | `early.deployer` | `test_deployer_history_never_uses_outcomes_learned_later` |
| Unknown risk is not safe (raises the floor) | `early.score.risk_score` | `test_scores_treat_missing_data_as_unknown_not_safe` |
| SOL price points stored once (conflict target = unique constraint) | `sm.sync.record_sol_price` | `test_sol_price_points_are_stored_once` |

## Known biases and how V2 handles them

* **Survivorship.** V1's market snapshots stop when a token leaves the filters. V2 follows every tracked event for
  7 days whatever the token does (pair vanishes → `present=false` → dead). The **legacy reconstruction** cannot do
  this for non-signalled tokens, so it is stored under its own strategy id `v1_research_legacy` and excluded from the
  baseline headline (opt-in with `include_legacy=true`).
* **Look-ahead in smart money.** `smart_wallets` are chosen from tokens that later rallied. Never re-score history
  with the current registry; use the `smart_wallet_hits` recorded in the snapshot at the time.
* **Selection.** V1 signals are only positives. Recall and FPR are computed only from live research events
  (scores ≥ 50 plus a 5 % deterministic sample below, weighted 1/rate); with no sampled negatives they are `None`.
* **Entry price optimism.** Outcomes use the observed price at the signal (a research reference). The backtester
  never fills at that price: first observed price after latency + delay.
* **Sampling resolution.** Points every pass (~60 s) in the first hour, 5 min to 24h, 30 min to 7 days; candles
  15 min. Intra-interval moves are invisible; a first crossing after a gap > 5 min is `ambiguous`.
* **Timestamps.** DexScreener gives no per-value time; `observed_at` is when the cycle's market data arrived, so
  values may be up to one provider cache period old. Insert times are never used as market times.

* **Smart money selection bias (V1 registry).** V1 wallets come from tokens that later rallied. V2 marks them
  `outcome_conditioned`, counts only their later trades, and discovers new wallets from an outcome-blind sample of
  captured candidates (losers included).
* **Price at detection.** V1 `wallet_trades` are priced by DexScreener when the tracker saw them. V2 keeps SOL-quoted
  trades exact in lamports and values USD from a recorded SOL price series (within 15 min), flagged otherwise.

* **Early discovery coverage.** Only tokens the paper curve engine watches are streamed. Wallet-level features
  (first buyers, wash, bundles, concentration) are `available: false` elsewhere and risk dimensions stay unknown,
  so unstreamed tokens can never look "clean". Receipt time stands in for block time on most early events.
* **Liquidity removal vs migration.** A removal within 10 minutes of graduation is a migration, not a rug.

## Monitoring

`GET /api/research/health` (dashboard: Research → Pipeline health): ingestion throughput (1h / 24h), freshness
(last observation, last outcome), missing-feature rate (24h), provider failures and rate limits by provider,
duplicates, dropped captures, outcome backlog (tracking / overdue), backtest queue and durations, row counts per
table (storage growth), worker heartbeats and checkpoints.

Early discovery: `GET /api/research/early/overview` (Research → Early discovery): tap received / dropped per
source and backlog, open and recent coverage gaps, events, decisions and lifecycle in 24 h, engine heartbeat;
`/api/research/early/db` gives the research engines' step timings and pool limits.
