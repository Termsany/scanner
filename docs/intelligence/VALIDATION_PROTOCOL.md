# Validation protocol (Phase 9 §14–§15)

EXPERIMENTAL. Scores are heuristic rankings, never probabilities. Nothing in this protocol changes trading.

## 1. What is compared

The 12 variants of `app.intel.alpha.compare.variants` on the same population: V1 baseline (the production score
at `LIVE_SIGNAL_MIN_SCORE`), early discovery, Alpha V2 complete and its ablations. Every variant selects from one
population of Alpha V2 evaluations that carry a population event (`population_event_id`), with sampling weights.

## 2. Data collection (Stage C onward)

| Item | Rule |
|---|---|
| Population | Every token the scanner's capture sees, evaluated by Alpha V2 at most once per pass (5 min); negatives sampled with `sample_weight` = 1 / rate |
| Labels | `intel_signal_outcomes`, horizons 1 m to 7 d; primary label: target +50 % before stop −20 % within 24 h (`t50_s20`), net of the outcome engine's costs |
| Maturity | An outcome counts only when `COMPLETE` (full horizon elapsed and priced); `DATA_UNAVAILABLE` / `EXPIRED` are reported, never imputed |
| Point in time | Features only from data with `available_at <= as_of` (ticks, security, quotes within the config's lead rule) |
| Versions | Each row stores `config_id`, `config_hash` and every component version; a comparison uses one config only |
| Quality | Data-quality rows (gaps, throttles, drops) are kept with the window they affect; windows with a recorded gap are flagged, not silently dropped |
| Regimes | `regime` stored per evaluation; results are reported per regime as well as pooled |
| Freeze | No weight, threshold or config change during a collection window. A change starts a new config id and a new window |

## 3. Splits

* **Development:** the first 80 % of time (chronological, `split_dev`). All exploration happens here.
* **Final test:** the last 20 %, opened **once**, after the owner approves the development write-up.
* Tokens are the unit: all evaluations of one token stay in one split (cluster-aware bootstrap for intervals).

## 4. Sample size: review of the "≈ 330 per arm" estimate

`GET /api/research/alpha/sample-size` (`app.intel.alpha.readiness.sample_size_review`) computes the figures below
from live data. Reference values (per arm, alpha 0.05 two-sided, power 0.8, pooled normal approximation):

| Hit rate p | +10 points | +5 points | Relative +50 % | +10 points, Bonferroni over 12 variants |
|---|---|---|---|---|
| 0.05 | 141 | 435 | 1,471 | 246 |
| 0.10 | 199 | 686 | 686 | 349 |
| 0.20 | 294 | 1,094 | 294 | 514 |
| 0.30 | 356 | 1,377 | 163 | 624 |

Findings:

1. **330 was slightly low even on its own assumptions** (unpooled formula); the pooled figure is 356.
2. **Dependence.** A token is evaluated many times. Counting rows instead of tokens overstates the sample by the
   design effect DEFF = 1 + (m − 1) · ICC, with m evaluations per token. The endpoint estimates ICC from the data
   (ANOVA estimator); with m = 5 and ICC = 0.8, DEFF = 4.2: 356 independent tokens ≈ 1,500 rows. **Count
   independent tokens**, one outcome per token per arm.
3. **Event rate.** The target-before-stop rate for most variants is expected well below 30 %. At 10 %, a
   10-point absolute lift is a doubling; a realistic relative +50 % lift needs ≈ 690 tokens per arm.
4. **Multiplicity.** 12 variants: with Bonferroni the 30 % / +10 pt case needs 624 per arm.
5. **Overlapping arms.** Variants select from one population, so arms are not independent samples. The numbers
   are a guide for when a comparison is worth reading, not a power guarantee; paired analyses (same tokens, two
   rankings at matched coverage, `matched_coverage_top_k`) are the primary comparison.

**Revised rule:** a V1 vs V2 comparison is read when each arm has **≥ 700 independent tokens with a COMPLETE
24 h outcome** in the development split (or the endpoint's figure at the observed rate, whichever is larger), with
Holm correction across variants. Calibration waits for ≥ 1,000 independent labelled tokens.

## 5. Analysis

* Primary: precision (target before stop) at matched coverage, net mean return (token-clustered bootstrap CI),
  per regime and pooled. Secondary: profit factor, drawdown, MFE / MAE, round-trip cost.
* Report every variant, including losers. No claim of improvement from fewer signals.
* A result holds only if it holds in at least two regimes and in the final test split.

## 6. Decision

A reviewed write-up goes to the owner. There is no automatic path from any result to paper or live trading.
