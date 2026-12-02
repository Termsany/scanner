"""Feature research (no production ML): missingness, correlation, conditional analysis, stability, ablation.

Everything runs on point-in-time features (snapshot.available_at <= event time) against measured outcomes.
Results carry their sample sizes; nothing here changes any score.
"""

from __future__ import annotations

import statistics
from datetime import datetime
from typing import Any

from app.intel.features import FEATURE_NAMES
from app.intel.stats import MIN_N, auc, spearman

NUMERIC_SKIP = {"dex_id", "quote_symbol", "curve_status", "security_providers"}
V1_COMPONENTS = ("security", "momentum", "smart_money")


def _y(r: dict[str, Any], horizon: str) -> float | None:
    o = r["outcomes"].get(horizon) or {}
    return o.get("net_return_pct") if o.get("status") == "COMPLETE" else None


def _num(v: Any) -> float | None:
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, (int, float)):
        return float(v)
    return None


def missingness(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    out = {}
    for f in FEATURE_NAMES:
        miss = sum(1 for r in rows if (r.get("features") or {}).get(f) is None)
        out[f] = {"missing": miss, "rate": round(miss / n, 4) if n else None}
    return {"n": n, "fields": out, "no_features": sum(1 for r in rows if r.get("features") is None)}


def correlations(rows: list[dict[str, Any]], horizon: str) -> dict[str, Any]:
    out = {}
    for f in FEATURE_NAMES:
        if f in NUMERIC_SKIP:
            continue
        xs, ys = [], []
        for r in rows:
            x, y = _num((r.get("features") or {}).get(f)), _y(r, horizon)
            if x is not None and y is not None:
                xs.append(x)
                ys.append(y)
        out[f] = {"n": len(xs), "spearman": spearman(xs, ys) if len(xs) >= MIN_N else None}
    return out


def conditional(rows: list[dict[str, Any]], feature: str, horizon: str, q: int = 5) -> list[dict[str, Any]]:
    """Mean outcome per quantile bucket of one feature."""
    pts = sorted(((_num((r.get("features") or {}).get(feature)), _y(r, horizon)) for r in rows),
                 key=lambda p: (p[0] is None, p[0] or 0))
    pts = [p for p in pts if p[0] is not None and p[1] is not None]
    if len(pts) < q:
        return []
    out = []
    for i in range(q):
        chunk = pts[i * len(pts) // q:(i + 1) * len(pts) // q]
        ys = [p[1] for p in chunk]
        out.append({"bucket": i + 1, "lo": chunk[0][0], "hi": chunk[-1][0], "n": len(ys),
                    "mean": round(statistics.fmean(ys), 4), "insufficient": len(ys) < MIN_N})
    return out


def stability(rows: list[dict[str, Any]], feature: str, horizon: str, period: str = "week") -> dict[str, Any]:
    """Correlation per period; stable = same sign in every period with enough data."""
    groups: dict[str, list[tuple[float, float]]] = {}
    for r in rows:
        x, y = _num((r.get("features") or {}).get(feature)), _y(r, horizon)
        if x is None or y is None:
            continue
        t: datetime = r["time"]
        k = f"{t.isocalendar()[0]}-W{t.isocalendar()[1]:02d}" if period == "week" else t.strftime("%Y-%m")
        groups.setdefault(k, []).append((x, y))
    per = {k: (spearman([a for a, _ in v], [b for _, b in v]) if len(v) >= MIN_N else None, len(v))
           for k, v in sorted(groups.items())}
    signs = {(c > 0) - (c < 0) for c, _ in per.values() if c is not None}
    return {"periods": {k: {"spearman": c, "n": n} for k, (c, n) in per.items()},
            "stable": len(signs) == 1 and 0 not in signs if signs else None}


def ablation(rows: list[dict[str, Any]], horizon: str, target: int = 50, stop: int = 20) -> dict[str, Any]:
    """AUC of the V1 total vs the total without one category, against 'target before stop'."""
    key = f"t{target}_s{stop}"
    data = []
    for r in rows:
        o = r["outcomes"].get(horizon) or {}
        h = (o.get("first_hit") or {}).get(key) if o.get("status") == "COMPLETE" else None
        comps = (r.get("components") or {})
        if h in ("target", "stop", "neither") and r.get("score") is not None:
            data.append((r["score"], comps, h == "target"))
    if len(data) < MIN_N:
        return {"n": len(data), "insufficient": True}
    base = auc([d[0] for d in data], [d[2] for d in data])
    out = {"n": len(data), "auc_v1": base, "without": {}}
    for c in V1_COMPONENTS:
        alt = [d[0] - (d[1].get(c) or 0.0) for d in data]
        a = auc(alt, [d[2] for d in data])
        out["without"][c] = {"auc": a, "delta": None if a is None or base is None else round(a - base, 6)}
    return out


def research_pack(rows: list[dict[str, Any]], horizon: str = "24h") -> dict[str, Any]:
    corr = correlations(rows, horizon)
    top = sorted((k for k, v in corr.items() if v["spearman"] is not None), key=lambda k: -abs(corr[k]["spearman"]))
    return {"n_rows": len(rows), "horizon": horizon, "missingness": missingness(rows), "correlation": corr,
            "conditional": {f: conditional(rows, f, horizon) for f in top[:5]},
            "stability": {f: stability(rows, f, horizon) for f in top[:5]},
            "ablation": ablation(rows, horizon), "note": "research only; no score uses these numbers"}
