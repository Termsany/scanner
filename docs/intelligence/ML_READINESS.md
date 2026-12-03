# ML readiness (Phase 9 §17)

**Current status: NOT_READY.** No model is designed, trained or deployed in this phase.

`GET /api/research/alpha/ml-readiness` (`app.intel.alpha.readiness.ml_readiness`) reports the status from the
data. It can return only `NOT_READY` or `READY_FOR_OFFLINE_EXPERIMENT`; no status enables trading use.

## Requirements (all must hold)

| Requirement | Minimum | Why |
|---|---|---|
| Independent labelled tokens (COMPLETE 24 h outcome) | 1,000 | Calibration minimum already used by the project |
| Positive labels (tokens that hit the target) | 200 | ~10–20 events per candidate feature for a small model |
| Time span of labelled data | 60 days | Several market weeks |
| Regimes with ≥ 50 labelled tokens | 3 | A model must be tested outside one market mood |
| Held-out tokens (last 20 % of time) | 200 | A final test never used for development |
| Share of rows on one feature version | 90 % | No mixed feature definitions |
| Ticks without `available_at` | 0 | Point-in-time integrity (TIMESTAMP_INTEGRITY.md) |

## Why not now

* No production capture has run with Alpha V2 (Stage C has not started), so there are 0 labelled tokens.
* The positive rate is unknown; at 5 % a 1,000-token set has only ~50 positives, below the 200 required.
* Scores today are hand-set priors; a model trained before the validation protocol has a frozen baseline would
  have nothing to beat.

## When it says READY_FOR_OFFLINE_EXPERIMENT

Offline only: a pre-registered experiment on the development split, compared with the frozen V2 prior at matched
coverage, with the final split opened once. Any production use needs the owner's explicit decision and the
progressive activation stages (OPERATIONAL_READINESS.md).
