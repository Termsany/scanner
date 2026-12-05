# Provider coverage, limits and costs

No paid subscription is used or required by V2. Limits below are what the code is configured for (and what the
providers publish for keyless use at the time of writing); they can change, so the code backs off on 429 anyway.

| Provider | Used for | Limit in code | V2 share | Cost |
|---|---|---|---|---|
| DexScreener | Discovery lists; pairs/tokens (price, liquidity, volume, txns, created time) | lists 55/min, pairs 280/min (`DexScreenerClient`) | Outcome tracker: own budget `INTEL_OUTCOME_REQUESTS_PER_MINUTE=60`, 30 tokens per call (~12/min average estimated) | Free |
| GeckoTerminal | Trending/new pools; OHLCV candles | 26/min server-wide via Redis (`GeckoBudget`), worker priority | Backfill only: `--per-minute 10 --max-requests 200` default, inside the shared window | Free (keyless ~30/min) |
| RugCheck | Solana security (mint/freeze/LP/holders) | scanner only | none (captured from the scanner's cached report) | Free |
| GoPlus | EVM security; Solana fallback | scanner only | none | Free tier |
| Solana RPC (Helius / public) | Holdings of tracked wallets | scanner only | none | Existing plan |

## Three kinds of history

| Kind | What | How V2 gets it |
|---|---|---|
| Retrievable | Pool OHLCV (15 min, up to 1000 per call) | `backfill-candles`: resumable by event id, budgeted, exponential backoff with jitter, coverage gaps recorded |
| Reconstructable from Sirb's own DB | Score records with components, market snapshots (price, liquidity, vol 1h, mcap, buys/sells 1h), signals, wallet trades | `backfill-legacy`: checkpointed cursors per table, idempotent keys |
| Prospective only | Security flags at the time (DB keeps only the latest audit), holder lists, smart-money holdings at the time, m5/h6/h24 windows, boosts, discovery sources, rejected candidates, regime | Only from now on, via the capture (`INTEL_CAPTURE_ENABLED`) |

Legacy limits: market snapshots exist only while a token passed the filters (and 25h after a signal), so
reconstructed outcomes of non-signalled tokens are survivorship-biased → separate strategy id, excluded from the
headline baseline. Security fields in reconstructed snapshots are `not_point_in_time` unless the stored audit was
fetched before the score.

## Coverage-gap report

`GET /api/research/coverage` or `python -m app.intel.cli coverage`: per strategy, events and horizon status
counts (COMPLETE / DATA_UNAVAILABLE / EXPIRED), first and last event. Gaps from the backfill are recorded as
`coverage_gap` quality events (no pool, no candles in the window).

## Request budget arithmetic (estimate)

Outcome tracker: ~5,600 concurrently tracked tokens under the default profile; by cadence about 500k price points
a day → ~16,700 DexScreener calls/day (30 per call) ≈ 12/min average, bursts capped at 60/min. The scanner keeps
the remaining ~220/min of the pairs budget.

## Early discovery (Phase 5/6): providers, budgets and reliability (§20)

| Provider | Use | Budget / protection | Free-tier note |
|---|---|---|---|
| PumpPortal WebSocket | creates, trades, migrations | **no new connection**: the curve / graduation engines' existing sockets are tapped (multiplexing); their reconnect backoff applies | the trade stream covers only tokens the curve engine subscribes to |
| Helius WebSocket (bonding-curve accounts) | exact curve state per slot | same: existing subscriptions only, subscription limits are the curve engine's | processed commitment |
| Solana public RPC (`SOLANA_RPC_URL`, never `LIVE_RPC_URL`) | block time for a 5 % sample of creations | shared Redis budget `solana_rpc` (`INTEL_SM_RPC_PER_MINUTE`, research stops at per-minute − `INTEL_SM_RPC_SCANNER_RESERVE`); local cap `INTEL_DISCOVERY_RPC_PER_MINUTE` without Redis; circuit breaker | public endpoint rate limits; lookups are skipped, never queued, when refused |
| DexScreener | pool creation (from the scanner's snapshots) and inferred liquidity drops (from the outcome tracker's points) | no extra calls: stored rows are read through cursors | 30 s cache |

* **Backpressure.** The tap is a bounded deque (`INTEL_DISCOVERY_TAP_MAX`). When research falls behind, the oldest
  items are dropped, counted per source, and recorded as `tap_overflow` gaps. `emit` never blocks the feed.
* **Prioritization.** Scanner-critical requests keep the RPC reserve. Research requests use `try_take` (never
  wait); a refused request is skipped.
* **Incremental synchronization.** Stored sources use persistent cursors (`early:derive:*`); the tap's position
  is checkpointed (`early:ingest`).
* **Storage budgets.** At most `INTEL_TICK_MAX_PER_MINUTE` ticks are stored per minute (overflow counted as a gap).
  Ticks are kept 48 h, then become one-minute bars (kept 30 days).
* **Health.** `/api/research/early/overview` shows per-source received / dropped counts, backlog, and open gaps.

Unavailable with the current providers: holder counts and distributions, LP-holder lists, token transfers between
wallets, and block times for streamed trades (receipt time is used and labelled).
