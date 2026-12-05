# Scoring validation: V1 vs Alpha V2 (Phase 8)

**Status on 2026-12-03: no validation result exists.** Alpha V2 has never run on production data (it is off by
default and has not been deployed). Everything below is the method and the code that will produce a result once
outcomes accumulate. Nothing in this repository is evidence that V2 beats V1.

## Population

Every Alpha V2 evaluation with a shadow outcome event is one row:

* every CANDIDATE episode;
* a deterministic hash sample of the other decisions, at `INTEL_ALPHA_V2_SAMPLE_RATE` (0.25), weighted
  `1/rate`.

The existing outcome engine measures each event at the same horizons as V1. Every variant is judged on these
rows, at the same moment, with the same outcome. The population is identical.

## Variants (12)

* **Baselines:** `v1` (V1 total ≥ the live minimum and no V1 hard fail) and `v1_quality` (V1 with known security
  and no danger risk).
* **Single dimensions:** `smart_money_only` (SM V2 score ≥ 60), `early_only` (early score ≥ the early minimum) and
  `entry_timing_only` (entry class ENTER_CANDIDATE).
* **Ablations of the gates:**
  - `v2_no_manipulation`;
  - `v2_opportunity_risk` (without entry timing, execution and confidence);
  - `v2_no_entry_timing`, `v2_no_execution`, `v2_no_liquidity` and `v2_no_confidence`.
* **The full decision:** `v2_complete`.

The ablations come from the gate results stored at evaluation time. Nothing is evaluated a second time.

## Controls

* **Matched coverage.** Emitting fewer signals is not an improvement. Each ranked variant is also scored on its
  top-k rows, where k is the number of rows `v2_complete` selected.
* **Clustered uncertainty.** The intervals are 95 % intervals from a bootstrap that resamples tokens, not rows,
  because rows of one token are not independent.
* **Leakage.** Rows are split chronologically. Only the first 80 % ("development") is reported. The remaining 20 %
  is the final test set; it is not exposed and must not be used for tuning (`app.intel.stats.guard_test_split`).
* **Costs.** Returns are the outcome engine's `net_return_pct` (after its fee and slippage model, the same for every
  variant). A hit is the target move (default +50 %) reached before the stop (default −20 %).
* **Multiple testing.** No p-value picks a winner among 12 variants. The count is shown so a correction can be
  applied.

## How much data

| Stage | Independent outcomes | What can be said |
|---|---|---|
| Descriptive | ≥ 30 per variant (`stats.MIN_N`) | Rates and means with wide intervals; no claim. |
| Detect a 10-point hit-rate difference near 30 % (α 0.05, power 0.8) | ≈ 330 per arm | Whether V2 differs from V1 on the development split. |
| Calibration (reliability curve, Brier, log loss, ECE) | ≥ 1,000 | Whether a score maps to an outcome rate. Until then a score is a ranking, never a probability. |

An outcome needs its full horizon (24 h by default) before it counts.

## Where to look

* `GET /api/research/alpha/compare?horizon=24h`
* `GET /api/research/alpha/calibration`
* the dashboard: **Research → Alpha V2 → Compare**

Both responses say whether each stage is reached.

## Before anything changes in trading

The final test split must confirm a development result once, and the result must hold across regimes. Then a
reviewed write-up goes to the owner, who decides explicitly. There is no automatic path from any result here to
paper or live trading.
