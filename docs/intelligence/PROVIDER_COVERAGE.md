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
