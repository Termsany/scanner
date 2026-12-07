"""Offline training for Alpha ML V3, gated on ML readiness.

`train_offline` refuses to fit anything while `app.intel.alpha.readiness.ml_readiness` says NOT_READY (1,000
independent labelled tokens, 200 positives, 60 days, 3 regimes, 200 held-out tokens, one feature version, no ticks
without available_at). That is the project's rule, not a default: there is no flag to skip it.

When the data is ready, it:
  1. keeps the development split only (the final 20 % is not read unless `open_final` is passed, once, after the
     owner approves the development write-up);
  2. runs walk-forward folds with purge and embargo (splits.py) and checks every fold's invariants;
  3. fits the logistic model on each fold's training rows and scores the test rows; scores V1 and the frozen V2
     prior on the same rows;
  4. compares at matched coverage (k = 10 % of the test window, at least 5) and by AUC;
  5. labels the result `offline_candidate` only if the model beats the V2 prior's precision@k in a majority of
     folds AND its mean AUC is higher; otherwise `rejected`. Both are written to the registry with the dataset
     hash, folds, metrics and weights, so the result can be reproduced and audited.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from app.intel.ml import DATASET_VERSION, ML_VERSION
from app.intel.ml.dataset import check_leakage, dataset_hash, summarize
from app.intel.ml.metrics import auc, brier, precision_at_k
from app.intel.ml.models import LogisticModel, PriorBaseline, V1Baseline
from app.intel.ml.splits import assert_no_overlap, purge_before, split_final, walk_forward

Example = dict[str, Any]


class InsufficientData(RuntimeError):
    def __init__(self, readiness: dict[str, Any]) -> None:
        self.readiness = readiness
        super().__init__("ML readiness is NOT_READY: " + "; ".join(readiness.get("blockers") or []))


def readiness(examples: list[Example], summary: dict[str, Any] | None = None, *, horizon: str = "24h",
              hit_key: str = "t50_s20") -> dict[str, Any]:
    """The project's ML readiness check (one definition: app.intel.alpha.readiness) over dataset examples."""
    from app.intel.alpha.readiness import ml_readiness
    from app.intel.ml.splits import _t

    rows = []
    for e in examples:
        chain, token = e["key"].split(":", 1)
        rows.append({"chain": chain, "token": token, "time": _t(e["as_of"]), "regime": e.get("regime"),
                     "feature_version": e.get("feature_version"),
                     "outcomes": {horizon: {"status": "COMPLETE",
                                            "first_hit": {hit_key: "target" if e["y"] == 1 else "stop"}}}})
    summary = summary or {}
    pit = {"ticks_unknown_availability": int(summary.get("ticks_unknown_availability") or 0)}
    return ml_readiness(rows, horizon=horizon, hit_key=hit_key, pit=pit)


def _k(n: int) -> int:
    return max(5, n // 10)


def evaluate_walk_forward(dev: list[Example], *, folds: int = 4, embargo_hours: float = 6.0,
                          l2: float = 1.0, iters: int = 25) -> dict[str, Any]:
    """Fit and score on every fold. Pure: no I/O, no readiness check (train_offline does that)."""
    check_leakage(dev)
    out = []
    for f in walk_forward(dev, folds=folds, embargo=timedelta(hours=embargo_hours)):
        assert_no_overlap(f)
        tr, te = f["train"], f["test"]
        if not tr or not te or len({e["y"] for e in tr}) < 2:
            out.append({"fold": f["fold"], "skipped": "a class is missing in train, or a side is empty",
                        "train": len(tr), "test": len(te)})
            continue
        y = [e["y"] for e in te]
        w = [float(e.get("weight") or 1.0) for e in te]
        k = _k(len(te))
        m = LogisticModel(l2=l2, iters=iters).fit(tr)
        p = m.predict(te)
        res = {"fold": f["fold"], "test_start": f["test_start"], "test_end": f["test_end"], "train": len(tr),
               "test": len(te), "purged": f["purged"], "k": k, "test_positive_rate": round(sum(y) / len(y), 4)}
        for name, scores in (("v3", p), ("v2_prior", PriorBaseline().predict(te)), ("v1", V1Baseline().predict(te))):
            res[name] = {"auc": auc(scores, y), "precision_at_k": precision_at_k(scores, y, k, w)}
        res["v3"]["brier"] = brier(p, y)
        out.append(res)
    done = [r for r in out if "skipped" not in r]

    def mean(arm: str, key: str) -> float | None:
        vals = [r[arm][key] for r in done if r[arm][key] is not None]
        return round(sum(vals) / len(vals), 4) if vals else None

    wins = sum(1 for r in done if (r["v3"]["precision_at_k"] or 0) > (r["v2_prior"]["precision_at_k"] or 0))
    agg = {arm: {"mean_auc": mean(arm, "auc"), "mean_precision_at_k": mean(arm, "precision_at_k")}
           for arm in ("v3", "v2_prior", "v1")}
    beats = bool(done) and wins * 2 > len(done) and (agg["v3"]["mean_auc"] or 0) > (agg["v2_prior"]["mean_auc"] or 0)
    return {"folds": out, "folds_evaluated": len(done), "v3_wins_precision_vs_prior": wins, "aggregate": agg,
            "beats_prior": beats}


def train_offline(examples: list[Example], summary: dict[str, Any] | None = None, *, horizon: str = "24h",
                  hit_key: str = "t50_s20", folds: int = 4, embargo_hours: float = 6.0,
                  registry: Any = None, open_final: bool = False) -> dict[str, Any]:
    ready = readiness(examples, summary, horizon=horizon, hit_key=hit_key)
    if ready["status"] != "READY_FOR_OFFLINE_EXPERIMENT":
        raise InsufficientData(ready)
    dev, final, cut = split_final(examples)
    wf = evaluate_walk_forward(dev, folds=folds, embargo_hours=embargo_hours)
    # the model a final-test score refers to may use only labels known before the cut (purge + embargo)
    fit_rows = purge_before(dev, cut, timedelta(hours=embargo_hours)) if cut else dev
    model = LogisticModel().fit(fit_rows)
    record: dict[str, Any] = {
        "kind": model.kind, "status": "offline_candidate" if wf["beats_prior"] else "rejected",
        "label": hit_key, "horizon": horizon, "dataset_version": DATASET_VERSION, "ml_version": ML_VERSION,
        "dataset_hash": dataset_hash(examples), "dev_summary": summarize(dev), "final_fit_rows": len(fit_rows),
        "final_cut": cut.isoformat() if cut else None, "walk_forward": wf, "model": model.to_dict(),
        "readiness": ready, "summary": {"v3": wf["aggregate"]["v3"], "v2_prior": wf["aggregate"]["v2_prior"],
                                        "v1": wf["aggregate"]["v1"]},
        "never": "Offline research result. Not used by any trading, paper or signal path.",
    }
    if open_final:
        y = [e["y"] for e in final]
        w = [float(e.get("weight") or 1.0) for e in final]
        p = model.predict(final)
        k = _k(len(final))
        record["final_test"] = {"n": len(final), "k": k, **{
            name: {"auc": auc(s, y), "precision_at_k": precision_at_k(s, y, k, w)}
            for name, s in (("v3", p), ("v2_prior", PriorBaseline().predict(final)), ("v1", V1Baseline().predict(final)))}}
    if registry is not None:
        record = registry.register(record)
    return record
