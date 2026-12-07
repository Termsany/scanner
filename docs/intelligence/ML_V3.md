# Alpha ML V3 (Phase 10): offline machine learning

**Status: scaffolding only. No model has been trained.** Training is refused while
`ml_readiness` returns `NOT_READY` (ML_READINESS.md). On 2026-12-06 the research database held 0 labelled tokens,
because Stage C and Stage D have not started.

This phase follows the plans already approved:

- ROADMAP "Phase 10 candidates": weights fitted on walk-forward development folds with purge and embargo, only
  after enough outcomes.
- ML_READINESS.md: the data requirements and the offline-only rule.
- VALIDATION_PROTOCOL.md: development / final split, tokens as the unit, matched coverage, no automatic path to
  trading.

## Code: `backend/app/intel/ml/` (standard library only)

| Module | What it does |
|---|---|
| `dataset.py` | Builds point-in-time examples from the population rows (`research_alpha._population`). The features come from an allow-list of values Alpha V2 stored on the evaluation. The **decision time** is the later of `as_of` and the evaluation's `available_at` (when it was stored). **`label_available_at`** is the later of decision time + horizon and the outcome row's `computed_at` (when the label was actually written). Labels come only from `COMPLETE` outcomes, and pending or unavailable ones are never imputed. **`group`** is `dep:<chain>:<deployer>` when the export knows the launch's deployer, otherwise the token. JSONL export and import are hash-checked |
| leakage checks | `check_leakage` **raises** on any feature outside the allow-list, any post-`as_of` field (outcomes, returns, MFE/MAE, labels), any nested outcome blob, or a label time that is not after `as_of`. Reading a dataset file whose hash does not match also raises |
| `splits.py` | Final test = the last 20 % of groups (deployer, else token) by first-seen time; a group is never on both sides. Walk-forward folds inside development: an expanding training window; a purge drops training rows whose label is not known `embargo` hours before the test window; tokens that appear in the test window are removed from training. `assert_no_overlap` is checked before every fit |
| `models.py` | `LogisticModel`: L2 logistic regression fitted by Newton-IRLS, sample weights honoured, deterministic, about a second on one core for thousands of rows. The `Encoder` is fitted on training rows only (standardisation, missing-value indicators, one-hot regimes and entry classes). Baselines: `PriorBaseline` (frozen V2 `opportunity_score`) and `V1Baseline` (`v1_score`) |
| `metrics.py` | AUC, Brier, log-loss, precision@k at matched coverage |
| `train.py` | `train_offline` checks readiness first and raises `InsufficientData` with the blockers, so no flag skips it. Then it runs walk-forward on development only. A model is `offline_candidate` only if it beats the V2 prior's precision@k in a majority of folds **and** its mean AUC is higher; otherwise it is `rejected`. `--open-final` scores the final split once, after the owner approves the development write-up. The model it scores is fitted only on development rows whose label was known `embargo` hours before the cut. Precision@k is weighted by the population sampling weight |
| `registry.py` | A JSON file per model plus an index, in a folder you choose. Statuses: `rejected`, `offline_candidate`. It refuses any record that was not trained on `READY_FOR_OFFLINE_EXPERIMENT` data. **`promote()` always raises**: shadow, paper or live use needs a new, owner-approved design |
| `__main__.py` | CLI: `export` (research DB → dataset file, read-only), `readiness`, `train`, `list` |

API: `GET /api/research/alpha/ml/compare` (admin + second factor). It shows V1 and the V2 prior on the development
split at matched coverage, plus the latest V3 registry record if `INTEL_ML_REGISTRY_DIR` is set. V3 is never scored
in the API. Dashboard: Research → "V1 · V2 · V3 (ML, offline)".

Isolation: `tests/test_ml_v3.py` checks that no module outside `app/intel` and the research API imports
`app.intel.ml`. It also checks that the offline CLI loads neither SQLAlchemy, FastAPI, httpx nor redis.

## Offline training on the owner's Windows computer

Nothing is installed beyond Python 3.12. No database or network access is needed.

1. On the VPS, inside the research worker container (read-only towards the database), once data exists:
   `python -m app.intel.ml export --out /data/ml/dataset-24h.jsonl`. Copy the file down with `scp`.
2. On Windows, from a checkout of this repository:
   `powershell -ExecutionPolicy Bypass -File tools\ml\train-offline.ps1 -Data C:\path\dataset-24h.jsonl`
   The script prints readiness. It trains only if readiness allows, and writes the registry to `ml-registry\`
   next to the dataset.
3. To show the result on the dashboard, copy the registry folder to the research volume and set
   `INTEL_ML_REGISTRY_DIR` for the api. That is a production configuration change and needs owner approval.

## What has to happen before the first fit

1. Stages B → D (the hand-over), so that V1 and V2 signals and outcomes accrue. See V1_V2_PAPER_SHADOW.md and the
   approval order there.
2. Readiness reaches `READY_FOR_OFFLINE_EXPERIMENT`: ≥ 1,000 independent labelled tokens, ≥ 200 positives,
   ≥ 60 days, ≥ 3 regimes with 50 tokens each, ≥ 200 held-out tokens, one feature version ≥ 90 %, and 0 ticks
   without `available_at`. At the planned capture rates, that is at least 60 days after Stage D.
3. Pre-register the experiment (label, horizon, folds, embargo, success rule) in a short write-up before the first
   `train`.

## Review 2026-12-07 (before merge)

These were fixed on this branch, and each has a test in `tests/test_ml_v3.py`:

1. The decision time used `as_of`, not the evaluation's storage time (`available_at`).
2. The label availability time ignored the outcome's `computed_at`. The leakage check now also refuses any
   `label_available_at` earlier than `as_of + horizon`.
3. With `--open-final`, the final model was trained on development rows whose labels resolved after the cut. It
   is now purged with the same embargo.
4. Sibling launches of one deployer could sit on both sides of a split. Splits are now grouped by deployer.
5. Precision@k ignored the negative-sampling weights.

Checked and found point-in-time:

- Smart Money wallet metrics use only campaigns with `closed_detected_at <= as_of`.
- Deployer reputation uses only launches with `outcome_known_at <= as_of`.
- Alpha V2 inputs are loaded with `available_at <= as_of`.

Still open:

- Smart Money wallet clusters are not a split group: the tokens one cluster bought can sit on both sides. Wallet
  identities are not model features, so this correlates the folds but does not leak labels.
- Calibration, drift monitoring and challenger models: see "Remaining requirements" in the hand-over note. They
  are not built, on purpose, until real data exists.
