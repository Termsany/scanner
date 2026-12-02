# Early Discovery Intelligence (Phase 5): shadow, off by default

Flags: `INTEL_DISCOVERY_ENABLED` installs the tap; `INTEL_EARLY_ENABLED` runs the engine. Both default to
`false`. Nothing here is read by V1 scoring, the paper engines, LiveTrader, copy trading or any user account path.
`tests/test_intel_isolation.py` and `tests/test_early_discovery.py::test_v1_feeds_do_not_import_research_code`
check this.

## Sources (audit, §3)

Sirb already has these streams open, so the early-discovery work reuses them. **No new connection was opened.**

| Source | Opened by | What it gives | Timestamps | Gaps / limits |
|---|---|---|---|---|
| PumpPortal `subscribeNewToken` / trades / migrations | `app/curve.py` (paper curve engine) | creates (with dev wallet and initial buy), buys and sells with wallet, SOL and token amounts, migrations | **no block time, no slot**: receipt time only | trades only for tokens the curve engine subscribed to; amounts are provider floats |
| Helius bonding-curve account subscriptions | `app/curve.py` | exact u64 reserves at a processed slot, the complete flag | slot (processed); receipt time | only tokens the curve engine watches; no wallet |
| PumpPortal migrations + the migration transaction (`getTransaction`) | `app/grad.py` | graduation, PumpSwap pool, block time and slot | **block time** (confirmed) | one RPC lookup per graduation, already made by the graduation engine |
| DexScreener pool data (scanner feature snapshots) | scanner | pool creation as reported by DexScreener, liquidity | provider creation time | 30 s cache; only tokens that pass the scanner's discovery |
| V1 wallet tracker (`wallet_trades`) | `app/wallet_tracker.py` | tracked wallets' buys and sells | block time | tracked wallets only |
| Sampled `getTransaction` on token creation signatures | early engine (`enrich`) | block time for a deterministic sample (`INTEL_DISCOVERY_RPC_SAMPLE_RATE`, 5 %) | block time | public RPC, shared budget with a scanner reserve, circuit breaker |

The tap only works while the curve and graduation engines run (they are paper engines with their own switches). When
they are off, early discovery receives nothing and says so: the overview shows zero events, and gaps are recorded.

## Event model (§4)

Kinds: `TOKEN_CREATED`, `POOL_CREATED`, `FIRST_TRADE`, `SWAP`, `LIQUIDITY_ADDED`, `LIQUIDITY_REMOVED`,
`BONDING_CURVE_PROGRESS`, `TOKEN_GRADUATED`, `WALLET_ENTRY`, `WALLET_EXIT`. Table: `intel_ed_events`.

Every event carries:

* `event_time` and `time_source` (chain | provider | receipt; NULL when nobody says);
* `detected_at` (when Sirb received it), `ingested_at`, and `available_at` (point-in-time reads use this);
* `commitment` (processed | confirmed | finalized | provider), `confidence` and `provider`.

Correctness rules:

* **Idempotent.** Each event has a deterministic `event_key` with a unique constraint and ON CONFLICT DO NOTHING. A
  recent-key set saves round trips; a restart that forgets the set cannot create duplicates.
* **Out of order.** Rows keep their own times; nothing depends on arrival order.
* **Finality.** A confirmed source for a transaction upgrades the same transaction's provisional events.
* **Gaps are rows** (`intel_ed_stream_gaps`): stream disconnect and reconnect, tap overflow (dropped items counted
  per source), process restart (the tap is in memory), and tick-budget overflow.
* **Bounded.** The tap holds at most 20,000 items. One drain pass takes at most 5,000 items and stores at most
  3,000 ticks per minute; short transactions throughout.

## Discovery latency (§5)

The latency module (`app/intel/early/latency.py`) gives p50 / p95 / p99 with the sample size; it reports no
percentile under 5 values. Three separate measures:

* **Same-token lag.** For tokens seen by two or more sources: how far each source's first detection trails the
  first source. This is the fair comparison and needs no block time. Also reported: the share of tokens on which
  each source was first.
* **Source delay** (`detected_at - event_time`). Only where `event_time` is block time or provider time. PumpPortal
  creates have neither, so they are listed as "not measurable", except the enriched sample.
* **Internal delay** (`ingested_at - detected_at`): the research pipeline's own delay.

Validation also reports the **lead over the scanner**: early detection versus the scanner's first market data for
the same token.

## Token lifecycle (§6)

States (versioned `tl-1.0.0`): CREATED, FIRST_LIQUIDITY, FIRST_TRADES, EARLY_ACCUMULATION, GROWING_ACTIVITY,
GRADUATING, GRADUATED, EXPANSION, DISTRIBUTION, LIQUIDITY_DETERIORATION, INACTIVE, UNKNOWN.

* Each state comes from rules checked in priority order, using evidence available at `as_of` only.
* Each result records its evidence and a confidence: high = trades and state both present, medium = one, low =
  neither.
* Transitions are append-only (`intel_ed_lifecycle_events`).
* No path is assumed: tokens skip states, go back, or stay UNKNOWN.

## First-buyer intelligence (§7)

The first N observed buyers (`INTEL_EARLY_FIRST_BUYERS`, 20) within `INTEL_EARLY_FIRST_WINDOW_S` (300 s). All wallet
knowledge is taken **as of the token's launch**: registry state, V2 metrics, clusters and funding edges.

* A wallet promoted after the launch is not counted as smart money
  (`test_first_buyers_are_judged_with_wallet_state_at_launch`).
* Measured:
  - eligible smart wallets
  - independent entities (cluster-adjusted)
  - quality and copyability medians
  - developer-linked buyers
  - entity concentration
  - shared funders
  - size distribution
  - time between buys
  - early selling
* Wallets are known only for streamed trades. Without them the result is `available: false` with a reason, never
  zeros.

## Momentum features (§8)

Windows: 5 s, 15 s, 30 s, 1 min, 3 min, 5 min and 15 min (`app/intel/early/momentum.py`, `mf-1.0.0`).

**Resolution rule:** a window uses a source only when the source's resolution is at most a third of the window,
and no coverage gap overlaps the window or its baseline. Minute candles are never interpolated into seconds.

Features:

* trade rate
* unique buyers and sellers, and buyer growth
* buy/sell imbalance
* net independent flow (cluster-adjusted)
* volume acceleration
* liquidity change and acceleration
* exact net SOL flow from the curve reserve
* price return and acceleration
* market-cap growth (equal to the price return: fixed supply)
* trade-size median, p90 and Gini
* accumulation persistence
* top-3 buyer concentration
* sell pressure

Holder growth is **always unavailable**: no open feed gives holder counts.

## Early Discovery Score (§10): experimental, `es-1.0.0-exp`

| Component | Prior weight | From |
|---|---|---|
| Discovery freshness | 0.15 | age since launch / first detection (0 at 30 min) |
| Independent buyer growth | 0.20 | 5 min unique buyers, 1 min buyer growth, net independent groups |
| Smart money participation | 0.15 | eligible first buyers (as of launch) |
| Liquidity quality | 0.15 | curve / pool SOL reserve (log scale) |
| Accumulation persistence | 0.15 | share of 5 min sub-windows with net inflow |
| Activity acceleration | 0.10 | 1 min volume vs. the previous minute |
| Entry availability | 0.10 | lifecycle: inactive or deteriorating = 0 |

**Data confidence** is reported separately: available weight × coverage.

* The score is the weighted mean of the **available** components.
* It is `None` when less than half of the weight is available.
* It is not a probability, and no live path reads it.
* The weights are priors: they change only with validated evidence, and any change bumps the version.

## Shadow signals (§18)

A shadow decision of "signal" needs:

* early score ≥ `INTEL_EARLY_SIGNAL_MIN_SCORE` (65);
* risk ≤ `INTEL_EARLY_MAX_RISK` (60), with risk confidence ≥ 0.3;
* data confidence ≥ 0.4;
* entry available;
* no observed high-severity bundle, developer accumulation or liquidity removal.

Otherwise the decision is "rejected", **with its reasons**. Both are stored in `intel_ed_token_scores`.

Signals and near-misses (within 15 points) become `intel_signal_events` rows with mode `shadow` and strategy
`shadow:early_discovery_shadow`, at most one per token per hour. The existing outcome tracker measures them. They
never create a `signals` row and are never published.

## Validation (§19)

`app/intel/early/validate.py`, `/api/research/early/validation`. Everything is gated at 30 measured outcomes
(`MIN_N`); below that the answer is "insufficient".

* **Comparisons:**
  - manipulation filter on vs. off
  - organic vs. gross volume
  - independent vs. raw buyers
  - SM V2 alone vs. SM V2 plus the early score
  - deployer history
  - short copy delays measurable vs. not
  - discovery lead over the scanner
* **Metrics:**
  - precision with a Wilson CI
  - net expectancy with a token-bootstrap CI
  - profit factor, drawdown, false-positive rate
  - missed opportunities (rejected, ≥ +50 %), coverage
  - MFE / MAE medians, execution availability
* **Robustness:** walk-forward folds (purged, embargoed) and feature ablation.

**No result is claimed yet.** Nothing has run with the flags on, so there is no data.

## Assumptions and limitations

* Coverage is limited to the tokens the paper curve engine watches. PumpPortal trade streams cover only the
  tokens the curve engine subscribes to; the existing connection and subscriptions are reused as they are. No
  new subscription, paid or free, was added.
* PumpPortal amounts are floats; integer units derived from them are approximate (flag `provider_float`).
* Receipt time stands in for block time on most events, so source delay is only measurable on the sample.
* Liquidity removals from DexScreener readings are inferred (provider numbers, 30 s cache), not transactions.

## Storage

Estimated at 300 tokens/hour streamed. These are not measured on production.

* Raw ticks are kept 48 h, then become one-minute bars (kept 30 days).
* Ticks: about 120 B of data per row plus indexes, roughly 400 B in total.
* At the 3,000-ticks-per-minute cap, the upper bound is about 1.7 GB per 48 h of raw ticks.
* The typical load is far lower. The overview shows actual counts.
