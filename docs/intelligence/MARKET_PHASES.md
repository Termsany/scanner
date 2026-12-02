# Market phases (Phase 8): EXPERIMENTAL

`app/intel/alpha/phase.py` (mp-1.0.0-exp) gives each evaluation an explainable market phase. A phase is a rule
over point-in-time features. Rules are checked in a fixed order and the first that holds wins. Not every token
follows a cycle, so when no rule holds with enough evidence the answer is **UNKNOWN**, not a guess.

## Rules, in order

| # | Phase | Inputs (any known input lets the rule run) |
|---|---|---|
| 1 | INACTIVE | chart price age, trade rate |
| 2 | LIQUIDITY_DETERIORATION | 15-min liquidity change |
| 3 | DISTRIBUTION | smart-money selling pressure, sell pressure, independent net groups, drawdown from high |
| 4 | EXHAUSTION | volume acceleration, buyer growth, drawdown from high (with a high extension score) |
| 5 | OVEREXTENDED | return since discovery, 15-min volatility (with the extension score) |
| 6 | BREAKOUT | 5-min return vs volatility, volume acceleration, buyer growth, near the high |
| 7 | PRE_BREAKOUT | 15-min range within volatility, flow persistence, buy/sell imbalance |
| 8 | HEALTHY_PULLBACK | drawdown after an up-move, sell pressure, liquidity holding |
| 9 | REACCUMULATION | drawdown stabilising, persistence, smart-money net flow |
| 10 | CONFIRMED_ACCUMULATION | independent qualified buyers, qualified net flow, persistence |
| 11 | EARLY_ACCUMULATION | imbalance, buyer growth, independent net groups |

Deterioration and distribution come first because they matter most for an entry.

## Evidence beyond price

Price alone never decides a phase other than INACTIVE. Price-only inputs are price age, returns, volatility and
drawdown. A rule whose known inputs are all price-only is rejected with "price-only evidence", unless a
manipulation indicator is present. OVEREXTENDED also needs sell pressure, volume acceleration or smart-money flow.
INACTIVE without a trade stream has strength 0.5 and says "no trade stream (data gap?)".

## Confidence

`confidence = (share of the rule's inputs that are known) × resolution × strength`

* Resolution is 1.0 with tick data, 0.7 with DexScreener snapshots, 0.5 otherwise.
* Strength is how clearly the conditions held, clipped to 0.5–1.0.

The result also lists the evidence, the missing inputs, the previous phase and whether it changed. Phase changes
are stored in `intel_av2_phase_transitions`.

## Status

The rules and thresholds are priors written before any outcome was measured. Which phases come before better
outcomes after costs is an open research question ([SCORING_VALIDATION.md](SCORING_VALIDATION.md)).
