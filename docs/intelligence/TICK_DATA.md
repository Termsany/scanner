# Tick-level market data (Phase 5, §9)

Table `intel_ed_ticks`. Downsampled table: `intel_ed_tick_bars`. Code: `app/intel/early/normalize.py` (`Tk`) and
`app/intel/early/ticks.py`.

## What a tick is

A tick is an **observed** price: the price a trade paid, or a curve's marginal price after a slot. It is **never an
executable quote**. Size, slippage and fees decide what a copier would pay; the copyability engine models those.

| Kind | Source | Fields |
|---|---|---|
| `swap` | PumpPortal buy/sell | wallet, side, token amount, SOL amount, effective price (SOL per token), transaction signature |
| `curve_state` | Helius bonding-curve account | slot, exact reserves → price, real SOL reserve as liquidity context |

Each tick stores:

* `ts` and `time_source`;
* slot, transaction and pool;
* side and wallet;
* `token_raw` and `quote_raw` as integer base units (`NUMERIC(78,0)` on PostgreSQL);
* `price_native` as an exact Decimal;
* `price_usd` with `usd_source`;
* `liquidity_native_raw`;
* the provider and flags.

## Units

* **Curve state.** Integers straight from the account (u64). The price is
  `(v_sol / 1e9) / (v_tok / 1e6)` as a Decimal. Tested to 2^64-1 on PostgreSQL.
* **PumpPortal amounts** are floats from the provider. They are converted with `Decimal(str(x))` to base units and
  flagged `provider_float`, because the provider already rounded them.
* **USD.**
  - `price_native` × the SOL/USD point nearest in time (within 15 min) from the research SOL series (Jupiter,
    recorded by the Smart Money engine).
  - With no point in range, `price_usd` stays NULL and the tick is flagged `usd_unavailable`. A USD price is never
    guessed.

## Quality checks

| Check | Rule | Effect |
|---|---|---|
| Duplicate | same key (provider, transaction / slot, time, side, wallet) | rejected by the unique key |
| Stale | a curve state whose slot is lower than one already seen | kept, excluded from features and bars |
| Abnormal price | more than 20× away from the median of the previous 20 good prices | kept, excluded |
| Multi-hop | a swap with a zero SOL leg (PumpPortal trades are single-pool, so this means a routed leg) | kept, excluded |
| Missing SOL price | no SOL/USD point within tolerance | `price_usd` NULL, flag |

Multiple pools are kept apart: `pool_address` on the tick, and `provider` on the bar. A token's curve and its
PumpSwap pool are never mixed into one bar.

## Retention and downsampling

* Raw ticks: `INTEL_TICK_RETENTION_HOURS` (48).
* Older ticks become one-minute bars per token and provider before they are deleted. A bar holds OHLC in SOL, the
  tick count, the swap count, buy and sell SOL volume, and unique wallets.
* Bars: `INTEL_TICK_BAR_RETENTION_DAYS` (30).
* Bars are built for whole minutes only, so a bar is never made from half a minute.
* Outcome statistics do not depend on raw ticks: outcomes come from the outcome tracker's own points.

**Budget:** at most `INTEL_TICK_MAX_PER_MINUTE` (3,000) stored per minute. Anything over is counted and recorded
as a `tick_budget` gap; it is never dropped silently.

## Copyability (1–20 s delays)

`sm.engine.ticks_for` now also returns stream ticks with a resolution of 1 s (receipt time), plus the old
on-chain trade prices and DexScreener points (30 s).

* The copyability rule is unchanged: a delay is evaluated only when a source of resolution ≤ the delay has an
  observation within `max(1 s, delay / 4)`.
* So 1, 3, 5, 10 and 20 s delays become measurable **for streamed tokens**.
* Smart Money copy outcomes also record 1, 5 and 20 s (`test_stream_ticks_make_short_copy_delays_measurable`).
* For every other token those delays stay "unavailable".

## Coverage

`/api/research/early/ticks` shows ticks, tokens and the USD-priced share per provider and kind, with resolution.
Coverage is the curve engine's watch list, not the whole chain.
