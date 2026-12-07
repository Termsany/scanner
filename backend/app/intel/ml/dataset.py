"""Point-in-time dataset for Alpha ML V3, built from the population rows the research API already uses
(`app.api.research_alpha._population`: one row per population event, the evaluation it was decided on).

Point in time. A feature is a value Alpha V2 stored on its evaluation at `as_of`; the loader that produced it reads
only rows with `available_at <= as_of` (app/intel/alpha/load.py, TIMESTAMP_INTEGRITY.md). The dataset adds:

  * an explicit allow-list of feature fields. Anything else on the row (outcomes, MFE/MAE, returns, decisions
    derived after the fact) can never reach a model, whatever the caller passes;
  * the decision time is the later of `as_of` and the evaluation's `available_at` (when it was stored and could be
    acted on); `as_of` in an example is that decision time;
  * `label_available_at` = the later of decision time + horizon and the outcome row's `computed_at` (when the
    outcome engine actually wrote the label). Walk-forward folds purge training rows whose label is not yet known
    when a test window starts (splits.py);
  * `group`: the unit kept whole across splits. The deployer (`dep:<address>`) when the export knows it, so
    sibling launches of one deployer never sit on both sides; otherwise the token;
  * labels only from COMPLETE outcomes. DATA_UNAVAILABLE / EXPIRED / pending rows are counted and left out,
    never imputed as negatives.

The output is plain dicts (JSON lines on disk), so the offline trainer needs neither the database nor SQLAlchemy.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from app.intel.ml import DATASET_VERSION

# the outcome engine's horizons (app/intel/outcomes.py) that the research API exposes
HORIZONS = {"1h": timedelta(hours=1), "6h": timedelta(hours=6), "24h": timedelta(hours=24),
            "72h": timedelta(hours=72), "7d": timedelta(days=7)}

# Numeric features stored on the evaluation at as_of. Missing stays missing (None): the model imputes with the
# training mean and adds a "missing" indicator, so absence is information, not a zero.
NUMERIC = ("v1_score", "smart_money_score", "early_score", "entry_score", "opportunity_score",
           "round_trip_cost_pct")
BOOLEAN = ("security_known", "n_danger_risks", "v1_hard_fail")
CATEGORICAL = {"regime": ("UNKNOWN",), "entry_class": ()}
FEATURES = NUMERIC + BOOLEAN + tuple(CATEGORICAL)

# Fields that exist on a population row but are known only after as_of. Their presence in a feature set is a
# leak; `check_leakage` refuses such a dataset outright.
FORBIDDEN = ("outcomes", "net_return_pct", "first_hit", "mfe_pct", "mae_pct", "label", "label_available_at",
             "exit_price", "pnl_usd", "pnl_pct", "status")


class LeakageError(ValueError):
    """The dataset breaks a point-in-time rule. Never caught and ignored: fix the data."""


def _utc(t: Any) -> datetime:
    if isinstance(t, str):
        t = datetime.fromisoformat(t.replace("Z", "+00:00"))
    if not isinstance(t, datetime):
        raise LeakageError(f"row time is not a datetime: {t!r}")
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _label(row: dict[str, Any], horizon: str, hit_key: str) -> int | None:
    o = (row.get("outcomes") or {}).get(horizon) or {}
    if o.get("status") != "COMPLETE":
        return None
    hit = (o.get("first_hit") or {}).get(hit_key)
    if hit == "target":
        return 1
    if hit in ("stop", "neither"):
        return 0
    return None


def build(rows: Iterable[dict[str, Any]], *, horizon: str = "24h", hit_key: str = "t50_s20"
          ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Population rows -> (examples, summary). One example per population event with a COMPLETE outcome."""
    if horizon not in HORIZONS:
        raise ValueError(f"horizon must be one of {sorted(HORIZONS)}")
    lag = HORIZONS[horizon]
    out: list[dict[str, Any]] = []
    skipped: Counter[str] = Counter()
    for r in rows:
        y = _label(r, horizon, hit_key)
        if y is None:
            skipped["no_complete_label"] += 1
            continue
        t = _utc(r["time"])
        if r.get("available_at"):
            t = max(t, _utc(r["available_at"]))
        known = t + lag
        done = ((r.get("outcomes") or {}).get(horizon) or {}).get("computed_at")
        if done:
            known = max(known, _utc(done))
        feats = {k: r.get(k) for k in FEATURES}
        key = f"{r['chain']}:{r['token']}"
        out.append({"key": key, "group": r.get("group") or key, "as_of": t.isoformat(),
                    "label_available_at": known.isoformat(), "y": y, "horizon": horizon,
                    "weight": float(r.get("weight") or 1.0), "feature_version": r.get("feature_version"),
                    "regime": r.get("regime") or "UNKNOWN", "x": feats})
    out.sort(key=lambda e: (e["as_of"], e["key"]))
    check_leakage(out)
    return out, summarize(out, skipped=dict(skipped), horizon=horizon, hit_key=hit_key)


def check_leakage(examples: list[dict[str, Any]]) -> None:
    """Refuse a dataset that breaks a point-in-time rule."""
    for e in examples:
        bad = set(e["x"]) - set(FEATURES)
        if bad:
            raise LeakageError(f"features outside the allow-list: {sorted(bad)}")
        leaked = set(e["x"]) & set(FORBIDDEN)
        if leaked:
            raise LeakageError(f"post-as_of fields used as features: {sorted(leaked)}")
        lag = HORIZONS.get(e.get("horizon") or "", timedelta(0))
        if _utc(e["label_available_at"]) <= _utc(e["as_of"]) or _utc(e["label_available_at"]) < _utc(e["as_of"]) + lag:
            raise LeakageError("label_available_at must be at least as_of + horizon")
        for k, v in e["x"].items():
            if isinstance(v, (dict, list)):
                raise LeakageError(f"feature {k} is a structure, not a value (outcome blobs are not features)")


def summarize(examples: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    toks = {e["key"] for e in examples}
    pos_toks = {e["key"] for e in examples if e["y"] == 1}
    times = [e["as_of"] for e in examples]
    fv = Counter(str(e.get("feature_version")) for e in examples)
    return {"dataset_version": DATASET_VERSION, "examples": len(examples), "tokens": len(toks),
            "positive_tokens": len(pos_toks), "positive_rate": round(sum(e["y"] for e in examples) /
                                                                     len(examples), 4) if examples else None,
            "first": times[0] if times else None, "last": times[-1] if times else None,
            "feature_versions": dict(fv), "regimes": dict(Counter(e["regime"] for e in examples)),
            "hash": dataset_hash(examples), **extra}


def dataset_hash(examples: list[dict[str, Any]]) -> str:
    h = hashlib.sha256()
    for e in examples:
        h.update(json.dumps(e, sort_keys=True, default=str).encode())
    return h.hexdigest()[:16]


def write_jsonl(path: Path, examples: list[dict[str, Any]], summary: dict[str, Any]) -> None:
    path = Path(path)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps({"_summary": summary}, default=str) + "\n")
        for e in examples:
            f.write(json.dumps(e, default=str) + "\n")


def read_jsonl(path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    examples, summary = [], {}
    with Path(path).open(encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            d = json.loads(line)
            if "_summary" in d:
                summary = d["_summary"]
            else:
                examples.append(d)
    check_leakage(examples)
    if summary.get("hash") and summary["hash"] != dataset_hash(examples):
        raise LeakageError("dataset file was changed after export (hash mismatch)")
    return examples, summary
