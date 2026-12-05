# Backtesting methodology (Intelligence V2)

**All backtest output is simulated.** The API and dashboard label it `simulated: true` / "SIMULATED".

## Inputs

* Events: `intel_signal_events` for the chosen strategy ids (V1 baseline, research, shadow, legacy), loaded in time
  order. Dead or data-less tokens are **kept** (they simply cannot fill: `no_fill_price`).
* Features: the event's feature snapshot, only if `available_at <= signal_time` (else dropped and counted as
  `lookahead_blocked`).
* Price path: `intel_price_observations` strictly after the signal, up to 7 days.
* Every run stores strategy id + version, feature schema version, dataset version (hash of event ids, times,
  entry prices and path lengths), config + hash, seed, git commit, assumptions, split and period.

## Simulator (deterministic, event-driven)

One priority queue of (time, priority, sequence) events: signal → entry fill → price ticks → exit fill. Ties are
broken by a fixed priority and insertion order, randomness comes only from `random.Random(seed)`. The same inputs,
config and seed produce identical trades in any input order (`test_runs_are_deterministic_and_dataset_versioned`).

| Component | Model (defaults) |
|---|---|
| Entry rule | stream ids, score range (75–100), min liquidity, max token age, chains, require security; hard fails never enter |
| Exit rule | TP (+50 %), SL (−20 %), trailing stop (from a peak threshold), max hold (24h) |
| Portfolio | size $100, start equity $1,000, max 5 positions, max exposure $500, max daily loss $100, duplicate window 6h |
| Latency / delays | 2 s decision latency, 3 s entry delay, 3 s exit delay; fill = first observed price at/after; none within 300 s → expired |
| Fees | DEX 25 bps per side; network fee per chain (SOL $0.002, ETH $1.5, Base $0.02, BSC $0.1) + $0.01 priority per tx |
| Slippage + impact | 100 bps + `impact_coeff × 2 × size / liquidity` per side |
| Liquidity cap | at most 2 % of pool liquidity → partial fill (`filled_frac`) |
| Failed transactions | Bernoulli(3 %) per attempt; fees paid; failed exits retry at the next tick (≤ 5 attempts) |
| Taxes | buy/sell tax from point-in-time security features (0 when unknown: optimistic, flagged in assumptions) |
| Same-bar TP and SL | counted as the stop (conservative), trade flagged `ambiguous` |
| Dead token | pair vanished while open → proceeds 0 |
| End of data | open positions marked at the last price (`end_of_data`) |

Gross PnL = price change only; net PnL = after every cost. They are always reported separately, plus failed-tx
fees. **Sensitivity**: the same run with cost multipliers 0, 0.5, 1, 2, 3 and latency multipliers 0.5, 1, 2, 4.

## Statistics (levels kept apart)

* Signal level (`stats.classification`): precision with Wilson CI; recall and FPR only when negatives were sampled
  (weighted 1/rate); unknown labels excluded and counted. Default label: +50 % before −20 % within 24h.
* Trade level (`stats.trade_metrics`): n, win rate (Wilson CI), mean return (seeded bootstrap CI), median,
  expectancy, profit factor, max drawdown; Sharpe / Sortino per trade only with n ≥ 30.
* Portfolio level (`stats.portfolio_metrics`): total return, max drawdown %, annualised daily Sharpe / Sortino only
  with ≥ 30 days.
* Every ratio from fewer than 30 items carries `insufficient: true`.

## Bias controls

* Chronological train / validation / test split (60/20/20), with an embargo of one max-hold between parts.
* Walk-forward (`stats.walk_forward`): rolling or anchored; train strictly before test; **purge** drops train items
  whose label window reaches the test window; **embargo** gap before each test window.
* **No tuning on the test set**: a `split=test` run must be `final=true`, and only one per config hash
  (`TestSetLocked`, HTTP 409). Tune on train/validation only.
* Baselines: random selection of the same number of trades from the same candidates (seeded), reported with every
  run; "all research candidates" via `strategy_ids=["v1_research"]` with `min_score=0`.

## Running

* Dashboard: Research → Backtests → "Run V1 baseline" (validation split).
* API: `POST /api/research/backtests` (StrictIn body, bounded fields) → 202 + run id; poll
  `GET /api/research/backtests/{run_id}`. One at a time, in a worker thread, `INTEL_BACKTEST_TIMEOUT_SECONDS`.
* Shell (long runs): `python -m app.intel.cli backtest --config cfg.json --split validation`.

## Known limits

Loader issues one price query per event (fine to ~50k events; batch it before larger runs). Resolution is the
observation interval. Liquidity between observations is assumed unchanged. MEV / sandwich losses are not modelled
beyond slippage.
