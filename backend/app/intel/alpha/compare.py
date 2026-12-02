"""V1 versus Alpha V2 baseline comparison and ablation (Phase 8, §20-22). Pure functions over stored evaluations
and the outcomes the existing outcome engine measured for their shadow events.

Population. Every Alpha V2 evaluation that has a shadow outcome event (every CANDIDATE episode, plus a
deterministic hash sample of the other decisions with sample_weight = 1 / rate) is one row. All variants are
judged on exactly these rows, at the same moment, with the same outcome: identical candidate population.

Variants (each a yes/no selection of the same rows):
  v1                      V1 total >= LIVE_SIGNAL_MIN_SCORE and no V1 hard fail
  v1_quality              v1, and security known with no danger risk ("V1 with improved data quality")
  smart_money_only        Smart Money V2 score >= 60
  early_only              early-discovery score >= INTEL_EARLY_SIGNAL_MIN_SCORE
  entry_timing_only       entry class ENTER_CANDIDATE
  v2_no_manipulation      the gates with the manipulation gate switched off
  v2_opportunity_risk     the gates without entry timing, execution and confidence ("with manipulation filters")
  v2_no_entry_timing / v2_no_execution / v2_no_liquidity / v2_no_confidence   single-gate ablations
  v2_complete             the full decision (SHADOW_ENTRY_CANDIDATE)

Matched coverage. Emitting fewer signals is not an improvement: every ranked variant is also scored on its top-k
rows by its own score, with k = the number of rows v2_complete selected, so precision is compared at equal
coverage.

Uncertainty. Means and rates carry 95 % intervals from a token-clustered bootstrap (rows of the same token are
resampled together: they are not independent). Below stats.MIN_N complete outcomes a variant is "descriptive
only". No p-value is reported for picking a winner among 13 variants; the number of variants is shown so readers
can apply a multiple-testing correction. Nothing here is a calibrated probability.

Leakage. Only the chronologically first `dev_share` of rows is used ("development"); the rest is the untouched
final test set and is not exposed here (app.intel.stats.guard_test_split governs the backtest API's test runs).
"""

from __future__ import annotations

import math
import random
import statistics
from datetime import datetime
from typing import Any, Callable

from app.intel.stats import MIN_N, wilson

Row = dict[str, Any]


def variants(v1_threshold: float, early_threshold: float) -> dict[str, tuple[Callable[[Row], bool],
                                                                             Callable[[Row], float | None] | None]]:
    def abl(name: str) -> Callable[[Row], bool]:
        return lambda r: (r.get("ablations") or {}).get(name) == "SHADOW_ENTRY_CANDIDATE"

    def v1(r: Row) -> bool:
        return r.get("v1_score") is not None and r["v1_score"] >= v1_threshold and not r.get("v1_hard_fail")

    return {
        "v1": (v1, lambda r: r.get("v1_score")),
        "v1_quality": (lambda r: v1(r) and bool(r.get("security_known")) and not r.get("n_danger_risks"),
                       lambda r: r.get("v1_score") if r.get("security_known") else None),
        "smart_money_only": (lambda r: (r.get("smart_money_score") or 0) >= 60, lambda r: r.get("smart_money_score")),
        "early_only": (lambda r: (r.get("early_score") or 0) >= early_threshold, lambda r: r.get("early_score")),
        "entry_timing_only": (lambda r: r.get("entry_class") == "ENTER_CANDIDATE", lambda r: r.get("entry_score")),
        "v2_no_manipulation": (abl("no_manipulation"), None),
        "v2_opportunity_risk": (abl("opportunity_and_risk_only"), None),
        "v2_no_entry_timing": (abl("no_entry_timing"), None),
        "v2_no_execution": (abl("no_execution"), None),
        "v2_no_liquidity": (abl("no_liquidity"), None),
        "v2_no_confidence": (abl("no_confidence"), None),
        "v2_complete": (lambda r: r.get("decision") == "SHADOW_ENTRY_CANDIDATE", lambda r: r.get("opportunity_score")),
    }


def _outcome(r: Row, horizon: str) -> dict[str, Any] | None:
    o = (r.get("outcomes") or {}).get(horizon) or {}
    return o if o.get("status") == "COMPLETE" else None


def _cluster_bootstrap(rows: list[Row], stat: Callable[[list[Row]], float | None], seed: int = 7,
                       n_boot: int = 400) -> tuple[float, float] | None:
    by: dict[str, list[Row]] = {}
    for r in rows:
        by.setdefault(f"{r['chain']}:{r['token']}", []).append(r)
    groups = list(by.values())
    if len(groups) < 2:
        return None
    rng = random.Random(seed)
    vals = []
    for _ in range(n_boot):
        sample = [x for g in rng.choices(groups, k=len(groups)) for x in g]
        v = stat(sample)
        if v is not None and math.isfinite(v):
            vals.append(v)
    if len(vals) < n_boot // 2:
        return None
    vals.sort()
    return round(vals[int(len(vals) * 0.025)], 6), round(vals[int(len(vals) * 0.975) - 1], 6)


def _wmean(rows: list[Row], horizon: str) -> float | None:
    xs = [(float(_outcome(r, horizon)["net_return_pct"]), float(r.get("weight") or 1.0)) for r in rows
          if _outcome(r, horizon) and _outcome(r, horizon).get("net_return_pct") is not None]
    w = sum(b for _, b in xs)
    return sum(a * b for a, b in xs) / w if w > 0 else None


def metrics(rows: list[Row], population_weight: float, horizon: str, hit_key: str) -> dict[str, Any]:
    done = [r for r in rows if _outcome(r, horizon)]
    nets = [float(_outcome(r, horizon)["net_return_pct"]) for r in done
            if _outcome(r, horizon).get("net_return_pct") is not None]
    hits = [(_outcome(r, horizon).get("first_hit") or {}).get(hit_key) for r in done]
    known = [h for h in hits if h in ("target", "stop", "neither")]
    tgt = sum(1 for h in known if h == "target")
    gains = sum(x for x in nets if x > 0)
    losses = -sum(x for x in nets if x < 0)
    w_sel = sum(float(r.get("weight") or 1.0) for r in rows)
    cum = peak = dd = 0.0
    for r in sorted(done, key=lambda r: r["time"]):
        x = _outcome(r, horizon).get("net_return_pct")
        if x is None:
            continue
        cum += float(x)
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    mfe = [float(_outcome(r, horizon)["mfe_pct"]) for r in done if _outcome(r, horizon).get("mfe_pct") is not None]
    mae = [float(_outcome(r, horizon)["mae_pct"]) for r in done if _outcome(r, horizon).get("mae_pct") is not None]
    n = len(nets)
    return {
        "n_selected": len(rows), "n_tokens": len({(r["chain"], r["token"]) for r in rows}),
        "coverage": round(w_sel / population_weight, 4) if population_weight > 0 else None,
        "n_complete": len(done), "descriptive_only": n < MIN_N,
        "net_mean_pct": None if _wmean(rows, horizon) is None else round(_wmean(rows, horizon), 4),
        "net_mean_ci_token_clustered": _cluster_bootstrap(rows, lambda s: _wmean(s, horizon)) if n >= 2 else None,
        "net_median_pct": round(statistics.median(nets), 4) if nets else None,
        "precision_target_before_stop": round(tgt / len(known), 4) if known else None,
        "precision_ci": wilson(tgt, len(known)) if known else None,
        "false_positive_rate_in_selection": round(1 - tgt / len(known), 4) if known else None,
        "profit_factor": None if losses == 0 else round(gains / losses, 4),
        "max_drawdown_pct_points": round(dd, 4),
        "mfe_median_pct": round(statistics.median(mfe), 4) if mfe else None,
        "mae_median_pct": round(statistics.median(mae), 4) if mae else None,
        "round_trip_cost_median_pct": (round(statistics.median(cs), 4) if (cs := [
            float(r["round_trip_cost_pct"]) for r in rows if r.get("round_trip_cost_pct") is not None]) else None),
    }


def split_dev(rows: list[Row], dev_share: float = 0.8) -> tuple[list[Row], datetime | None]:
    rows = sorted(rows, key=lambda r: r["time"])
    if not rows:
        return [], None
    k = int(len(rows) * dev_share)
    cut = rows[k]["time"] if k < len(rows) else None
    return rows[:k] if k < len(rows) else rows, cut


def sample_size_two_proportions(p: float = 0.3, delta: float = 0.10, z_a: float = 1.96, z_b: float = 0.8416) -> int:
    """Independent outcomes per arm to detect a `delta` difference in a hit rate near p (alpha 0.05, power 0.8)."""
    return math.ceil(2 * (z_a + z_b) ** 2 * p * (1 - p) / delta ** 2)


def compare(rows: list[Row], *, horizon: str = "24h", target: int = 50, stop: int = 20, v1_threshold: float = 75,
            early_threshold: float = 65, dev_share: float = 0.8) -> dict[str, Any]:
    hit_key = f"t{target}_s{stop}"
    dev, cut = split_dev(rows, dev_share)
    pop_w = sum(float(r.get("weight") or 1.0) for r in dev)
    vs = variants(v1_threshold, early_threshold)
    out: dict[str, Any] = {}
    sel_v2 = [r for r in dev if vs["v2_complete"][0](r)]
    k = len(sel_v2)
    for name, (pick, score) in vs.items():
        sel = [r for r in dev if pick(r)]
        m = metrics(sel, pop_w, horizon, hit_key)
        if score is not None and k > 0:
            ranked = sorted((r for r in dev if score(r) is not None), key=lambda r: (-float(score(r)), r["time"]))
            m["matched_coverage_top_k"] = {"k": k, **metrics(ranked[:k], pop_w, horizon, hit_key)}
        out[name] = m
    independent = len({(r["chain"], r["token"]) for r in dev if _outcome(r, horizon)})
    need = sample_size_two_proportions()
    return {
        "experimental": True, "simulated_outcomes": False, "calibrated": False,
        "population": {"rows": len(dev), "weighted": round(pop_w, 2), "held_out_rows": len(rows) - len(dev),
                       "held_out_from": cut.isoformat() if cut else None,
                       "split": f"chronological, first {int(dev_share * 100)}% (development only)"},
        "horizon": horizon, "label": hit_key, "variants": out, "n_variants": len(vs),
        "readiness": {
            "independent_tokens_with_outcome": independent,
            "descriptive_min": MIN_N,
            "comparison_min_per_variant": need,
            "calibration_min": 1000,
            "descriptive_ready": independent >= MIN_N,
            "comparison_ready": min((v["n_complete"] for v in out.values()), default=0) >= need,
            "calibration_ready": independent >= 1000,
            "note": ("Counts are of independent tokens; rows of one token are not independent. 30 outcomes allow "
                     "descriptive statistics only; a comparison needs ~%d complete outcomes per variant to see a "
                     "10-point hit-rate difference (alpha 0.05, power 0.8); calibration (reliability curve, Brier, "
                     "log loss) waits for >= 1000 independent labelled outcomes." % need),
        },
        "multiple_testing": f"{len(vs)} variants compared: apply Holm or Bonferroni before calling any one better",
        "note": "Heuristic rankings, not probabilities. Do not claim improvement from fewer signals.",
    }


def calibration(rows: list[Row], horizon: str, hit_key: str, score_key: str = "opportunity_score",
                bins: int = 10) -> dict[str, Any]:
    """Calibration research infrastructure (§22). The score is mapped to [0, 1] only to draw a reliability table;
    that mapping is NOT a probability. Brier / log loss are reported only for >= 1000 independent outcomes."""
    pts = []
    for r in rows:
        o = _outcome(r, horizon)
        s = r.get(score_key)
        h = (o or {}).get("first_hit", {}) and (o.get("first_hit") or {}).get(hit_key)
        if o and s is not None and h in ("target", "stop", "neither"):
            pts.append((min(1.0, max(0.0, float(s) / 100.0)), 1.0 if h == "target" else 0.0))
    table = []
    for b in range(bins):
        lo, hi = b / bins, (b + 1) / bins
        xs = [p for p in pts if lo <= p[0] < hi or (b == bins - 1 and p[0] == 1.0)]
        if xs:
            table.append({"bin": [lo, hi], "n": len(xs), "mean_score": round(statistics.fmean(p for p, _ in xs), 4),
                          "hit_rate": round(statistics.fmean(y for _, y in xs), 4),
                          "hit_rate_ci": wilson(sum(y for _, y in xs), len(xs))})
    ready = len(pts) >= 1000
    brier = ll = ece = None
    if ready:
        brier = round(statistics.fmean((p - y) ** 2 for p, y in pts), 6)
        eps = 1e-6
        ll = round(-statistics.fmean(y * math.log(max(eps, p)) + (1 - y) * math.log(max(eps, 1 - p)) for p, y in pts), 6)
        ece = round(sum(t["n"] / len(pts) * abs(t["mean_score"] - t["hit_rate"]) for t in table), 6)
    return {"n": len(pts), "ready": ready, "reliability": table, "brier": brier, "log_loss": ll,
            "expected_calibration_error": ece, "score": score_key, "calibrated": False,
            "note": "Scores are heuristic rankings; this table only measures how far they are from probabilities."}
