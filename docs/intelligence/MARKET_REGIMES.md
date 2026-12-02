# Market regimes (Phase 8): EXPERIMENTAL, segmentation only

`app/intel/alpha/regime.py` (rg2-1.0.0-exp) labels each chain every 15 minutes (`intel_av2_regimes`). It uses
only data Sirb already stores; nothing is back-filled or assumed.

## Inputs and votes

| Input | Vote |
|---|---|
| V1 capture regime bucket (median 1-hour change, share of rising candidates) | RISK_ON / RISK_OFF / RANGE_BOUND |
| SOL/USD series (Smart Money sync): hourly volatility ≥ 1.5 % | HIGH_VOLATILITY |
| same, trend ≥ 3 % in absolute value / below that | TRENDING / RANGE_BOUND |
| Launches in the last hour vs the 24-hour average: ≥ 1.5× / ≤ 0.5× | RISK_ON / RISK_OFF |
| Share of the last 24 h's launches whose outcome was died or rugged ≥ 97 %, with at least 20 known outcomes | RISK_OFF |
| Median candidate liquidity < $10k | LOW_LIQUIDITY |

## Label

* A label needs **at least two inputs**; otherwise it is UNKNOWN with the missing inputs listed.
* Most votes wins. Ties are broken by priority: HIGH_VOLATILITY, LOW_LIQUIDITY, RISK_OFF, RISK_ON, TRENDING,
  RANGE_BOUND.
* `confidence = (winning votes / all votes) × min(1, inputs / 4)`

## Use

Regimes **segment** research results: comparison tables can be split by regime. The prior has **no regime
overrides**, so no threshold depends on the regime. A regime may change a threshold only after a per-regime
result is validated on held-out data, and only with review.

Limits: no total DEX volume, no ETH-side native series, and the 97 % died share is a pump.fun base rate that needs
checking against stored outcomes.
