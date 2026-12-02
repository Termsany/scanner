# Sirb Alpha Intelligence V2: Architecture (Phase 1 and 2)

Status: research foundation. Every writer is behind an `INTEL_*` flag that is **off by default**. Nothing here
trades, scores live signals, or feeds the live trader or the paper engine.

## 1. What existed before V2 (inspection findings)

| Area | Where | What it keeps | Gap for research |
|---|---|---|---|
| Discovery | `scanner_worker.Scanner.discover` | DexScreener boosts/profiles, GeckoTerminal trending/new (every 3rd cycle), tracked-wallet buys, 25h follow-up of signalled tokens | Candidates that fail enrichment or filters are **not stored at all** |
| Market data | `tokens` (latest only), `market_snapshots` | Price, liquidity, vol 1h, mcap, buys/sells 1h per scored token per cycle | Only tokens that pass the filters (and signals for 25h). m5/h6/h24 windows, boosts, discovery sources are overwritten on `tokens` |
| Security | `security_audits` | **One row per token, overwritten** (latest only) | No point-in-time security history: using it for a past score is look-ahead |
| Smart money | `smart_wallets`, `wallet_trades`, `wallet_scores` | Registry and stats **as of now**; wallets auto-added because they held tokens that **later** rallied (`smart_money.discover`) | Re-scoring history with today's registry leaks the future. The score recorded at the time (`score_records`) is safe |
| Score | `scoring_engine.py` (`SCORE_VERSION=1.0.0`), `score_records` | Full breakdown per scoring, every cycle | Not linked to the market snapshot used; nothing for rejected candidates |
| Signals | `signals` | Score ≥ `LIVE_SIGNAL_MIN_SCORE` (75), no hard fail, 1h cooldown (DB + Redis `set_if_absent`) | Only positives: no negatives to measure recall / false negatives |
| Outcomes | `performance.py`, `signal_outcomes` | 1h/6h/24h return, peak, trough from own snapshots or GeckoTerminal 15m candles | Entry at the signal price (no latency), three horizons, no costs, no target-vs-stop order |
| Paper | `paper.py`, `curve.py`, `grad.py`, `sniper.py`, `scorecard.py` | Fills at market after ~3 s, flat 1.5 % slippage per side, gas + taxes for `costs=True`, bootstrap CI | No price impact vs liquidity, no failed tx, no partial fills; candle exits ignore intrabar order |
| Rate limits | `Http`, `GeckoBudget`, `RateLimiter` | DexScreener 55/min (lists) and 280/min (pairs); GeckoTerminal 26/min shared via Redis | Research jobs must stay inside these budgets |

Timestamp findings: most `created_at`/`captured_at` columns are the **insert** time, not the market time;
DexScreener returns no per-value timestamp; SQLite stores naive datetimes (helpers treat them as UTC).

## 2. V2 components

```
scanner cycle (unchanged scoring and signals)
   │  hands over what it already holds (no extra provider call), only when INTEL_CAPTURE_ENABLED
   ▼
CaptureDispatcher (app/intel/capture.py) ── background task, timeout, one in flight, drops counted
   │  every cycle: event-producing candidates;  every Nth cycle (INTEL_CAPTURE_EVERY_N_CYCLES): all candidates
   ▼
intel_candidate_observations ─ intel_feature_snapshots ─ intel_signal_events ─ intel_market_regime_snapshots
                                                             │
OutcomeTracker (app/intel/outcomes.py, INTEL_OUTCOMES_ENABLED) │ prices tracked tokens (DexScreener, own budget,
   │                                                          │ cadence by age), scores due horizons
   ▼                                                          ▼
intel_price_observations ─────────────────────────────► intel_signal_outcomes
                                                             │
Backfill (app/intel/backfill.py, CLI)  legacy tables + GeckoTerminal candles, checkpointed, budgeted
Backtester (backtest.py) + runner (runner.py)   intel_backtest_runs / intel_backtest_trades
Statistics (stats.py), baseline report (report.py), feature research (research.py)
Admin API (app/api/research.py) + /research dashboard, monitoring (monitoring.py)
```

### Module map

| Module | Role |
|---|---|
| `app/intel/models.py` | 12 additive `intel_*` tables, exact `Dec` type, `RawUnits` (NUMERIC(78,0)) |
| `app/intel/features.py` | Point-in-time feature snapshot, compact provenance, missing / stale lists, `available_at` |
| `app/intel/capture.py` | Cycle → rows; research and shadow events; regime; idempotent write; dispatcher |
| `app/intel/lifecycle.py` | Allowed state transitions (single place) |
| `app/intel/outcomes.py` | Horizon maths, ordering/ambiguity, dead tokens, tracker loop |
| `app/intel/backfill.py` | Legacy import, GeckoTerminal candles, coverage report |
| `app/intel/ratelimit.py` | Request budgets, exponential backoff with jitter |
| `app/intel/backtest.py` | Deterministic event-driven simulator, execution model, sensitivity |
| `app/intel/stats.py` | Signal / trade / portfolio metrics, CIs, splits, walk-forward, test-set guard |
| `app/intel/report.py`, `research.py` | V1 baseline breakdowns; ablation, correlation, conditional, stability, missingness |
| `app/intel/runner.py` | Look-ahead-safe loader; bounded background backtests |
| `app/intel/shadow.py` | Versioned experimental scores (`shadow:*`) |
| `app/intel/wallets.py` | Daily point-in-time wallet performance snapshots |
| `app/intel/retention.py`, `monitoring.py`, `cli.py` | Retention, health, shell jobs |

## 3. Safety and isolation

* **No live path.** `tests/test_intel_isolation.py` parses the trading modules (`live.py`, `paper.py`,
  `eth_trader.py`, `sniper.py`, `curve*.py`, `grad.py`, `orders.py`, `scoring_engine.py`, `smart_money.py`,
  `telegram_alerts.py`, …) and fails if any imports `app.intel` or mentions an `intel_` table; and parses every
  `app/intel` module and the research router and fails if any imports an executor/paper/account module or contains
  `Executor`, `sendTransaction`, `.publish(`, `redis_signal_channel` or `Signal(`.
* **Scanner untouched in behaviour.** The only scanner changes: `filter_reason()` (the same four checks in the
  same order; `passes_filters` now calls it, tested equal) and a hand-over that runs only when the flag is on and is
  wrapped in `try/except`. Scoring (`compute_alpha_score`) and signalling (`maybe_signal`) are unchanged.
* **Cannot slow the scanner.** The write runs in a background task with `INTEL_CAPTURE_TIMEOUT_SECONDS`; while one
  is running the next cycle's capture is dropped and counted (`capture_dropped`). The outcome tracker has its own
  DexScreener budget (`INTEL_OUTCOME_REQUESTS_PER_MINUTE`, default 60 of the 280/min the client allows).
* **Security controls kept.** Research endpoints use the same `check_password` gate as the admin API (admin
  session with a second factor under `ADMIN_REQUIRE_2FA`); request bodies subclass `StrictIn` (NaN/Infinity
  refused) with bounds on every number; `/api/research` responses are `Cache-Control: no-store`. `risk.py`,
  `tx_guard.py`, Redis fail-closed limits are untouched.
* **Shadow mode.** Shadow scores are stored as `intel_signal_events` with `mode='shadow'`, ids `shadow:<name>` and
  their own version; they never create a `signals` row and nothing reads them except research.

## 4. Flags

| Flag | Default | Effect |
|---|---|---|
| `INTEL_CAPTURE_ENABLED` | false | Scanner hands each cycle to the capture |
| `INTEL_CAPTURE_EVERY_N_CYCLES` | 5 | All candidates every Nth cycle; event candidates every cycle |
| `INTEL_RESEARCH_MIN_SCORE` | 50 | V1 scores ≥ this get a tracked research event |
| `INTEL_NEGATIVE_SAMPLE_RATE` | 0.05 | Deterministic sample of lower scores (weighted 1/rate) |
| `INTEL_OUTCOMES_ENABLED` | false | Outcome tracker loop in the worker |
| `INTEL_SHADOW_ENABLED` | false | Shadow scores computed and stored |
| `INTEL_RETENTION_DAYS` / `_SIGNAL_DAYS` | 90 / 365 | Retention |
| `INTEL_BACKTEST_*` | 200k events, 300 s, 1 at a time | Backtest bounds |

Recommended enable order: capture on staging for 24h → read `/research` health (storage growth, drops,
missing rate) → outcomes → production capture with the lean profile in DATA_DICTIONARY.md.
