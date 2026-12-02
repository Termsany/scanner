# Copy-latency research (`cp-1.0.0`, simulated)

Question: how much of a wallet's entry edge is left after Sirb sees the trade and copies it?

## Method (`copyability.py`)

For each wallet entry and each delay d in 1, 3, 5, 10, 20, 30, 60, 120, 300 s, the simulated copy buys at the
first observed price at or after `block_time + d` and exits when the wallet exits (or at the horizon), with costs:
detection, processing, provider and execution latency components, swap fee, slippage from pool liquidity and the
priority fee. A delay is **supported** only when the price data can resolve it: tick resolution <= d and an
observation within max(1 s, d/4) of the target time. Otherwise the point is reported as **unavailable** — never
interpolated.

Resolution today: DexScreener polling ≈ 30 s, Gecko candles 900 s, on-chain trade prices 0 s (only for tokens with
synced swaps). So 1–20 s points are usually unavailable until tick-level data exists.

## Copyability score

Separate from wallet quality, 0–1, at the first supported reference delay (10, 30, then 60 s):
0.4 × (copy mean after costs > 0) + 0.3 × copy win rate + 0.3 × share of the wallet's own mean return that
survives the delay. Entries with no route (pool too small for the copy size) are counted apart.

## Reading the curve

`/research` → Smart Money → Copy latency shows mean return after costs, entries, wallets and unavailable counts
per delay. Every number is SIMULATED. Measured live copy fills (live bot) are not part of it.
