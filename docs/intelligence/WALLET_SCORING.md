# Wallet scoring V2 (`ws-2.0.0-exp`, experimental)

A wallet score is a **ranking from 0 to 100, not a probability** and not calibrated (`calibrated=false` in every
answer). It is computed as of a time `t` from the wallet's reconstructed trades known at `t`.

## Trade reconstruction (`reconstruct.py`)

* Movements from raw transactions: token amounts in integer base units (`uiTokenAmount.amount`) with decimals,
  native SOL in lamports, tx fee and priority fee (fee − 5,000 × signatures) split across the tx's movements.
  Kinds: buy, sell, transfer_in, transfer_out, airdrop, native_in, native_out, failed. Multi-hop swaps collapse to
  the net change per mint; wrapped SOL counts as SOL.
* Ledger: FIFO lots, Decimal arithmetic, two units at once (USD and exact lamports for SOL-quoted trades).
  A position is a campaign from flat to flat; partial exits close part of a lot; dust under 0.5 % closes it.
* Transfers in and airdrops are **unknown-cost** lots: they never create profit; their sales are counted
  separately (`unknown_cost_positions`). Realized, unrealized, external transfers and cash flow are kept apart.
* V1 `wallet_trades` rows are imported with a flag (`from_wallet_trade`, 9 synthetic decimals, float origin).

## Metrics (`metrics.py`)

Closed trades with known cost, independent tokens, win rate, expectancy (mean return), median, profit factor,
max drawdown over the trade sequence, hold-time distribution, early entries (within 60 min of pool creation),
copy-sized trades (cost <= 1 % of pool liquidity), recent expectancy (14 days), last trade time, realized net
PnL in USD and lamports. Below `MIN_TRADES` (10) the wallet has no score.

## Dimensions and weights

| Dimension | Weight | Source |
|---|---|---|
| profitability | 0.22 | shrunk, winsorized mean return through a logistic (+25 % ≈ 0.73) |
| consistency | 0.14 | shrunk share of positive weeks, minus a penalty when one trade made > 50 % of the profit |
| early_discovery | 0.08 | shrunk accuracy of early entries |
| exit_quality | 0.06 | exit efficiency (exit price vs the best price while held, when known) |
| risk_management | 0.12 | median loss size and position concentration (HHI) |
| copyability | 0.14 | separate copy score (see `COPY_LATENCY_RESEARCH.md`) |
| independence | 0.08 | 1 / cluster size |
| recent_performance | 0.16 | recency-weighted (half-life 14 days), decays to neutral after 30 idle days |

Missing dimensions are dropped and the weights renormalised; the missing ones are listed with the score.

## Shrinkage, outliers, confidence

* Returns winsorized at ±200 % (one moon-shot cannot carry a wallet).
* Mean return shrunk toward 0 % with 10 pseudo-trades; rates toward 0.5 with 6.
* Confidence = n / (n + 20); the final score is shrunk toward 50 by (1 − confidence).
* Expectancy CI by bootstrap over trades; the registry needs the lower bound > 0 to qualify a wallet.

## Lifecycle (registry `rg-sm-1.0.0`)

DISCOVERED → OBSERVING (first trade) → CANDIDATE (10 closed trades on 5 tokens) → QUALIFIED (score >= 60,
confidence >= 0.33, expectancy CI lower bound > 0) → TRUSTED (40 trades over 30 days, score >= 65, recent
expectancy > 0). DEGRADED below 50; SUSPENDED after 45 idle days or score < 40 while degraded; EXCLUDED for a
medium/high-confidence bot, exchange, infrastructure or MEV label. Every transition is an event with reason,
evidence window and criteria version.

## What is not done

No parameter here was tuned on outcomes. Weights and thresholds are priors. Changing them requires a new version
and a validation run on the validation split only (`SMART_MONEY_VALIDATION.md`).
