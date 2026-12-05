"""Validation sample size (Phase 9 §15) and ML readiness (§17). EXPERIMENTAL; descriptive only.

Sample size. The Phase 7 figure (~330 per arm) is the textbook two-proportion size for a 10-point difference near
a 30 % hit rate, alpha 0.05 two-sided, power 0.8, assuming independent outcomes and two independent groups. None
of those hold exactly here:

* dependence: one token is evaluated many times (every pass), so outcomes cluster by token. The design effect
  DEFF = 1 + (m - 1) * ICC inflates the size, with m the mean evaluations per token and ICC the intra-token
  correlation of the hit label, estimated from the data (ANOVA estimator), never assumed;
* event rate: the observed target-before-stop rate in this market is far below 30 % for most variants; the needed
  size at the observed rate is reported next to the textbook one;
* multiplicity: 12 variants are compared; a Bonferroni alpha (0.05 / 12) is shown as the conservative bound;
* the arms overlap (variants select from one population), so this is a guide for when to look, not a power claim.

ML readiness. Returns NOT_READY unless every data requirement holds; even then the best it says is
READY_FOR_OFFLINE_EXPERIMENT. Nothing here trains, fits or deploys a model, and no status enables one.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import timedelta
from statistics import NormalDist
from typing import Any

from app.intel.alpha.compare import _outcome

Row = dict[str, Any]
N_VARIANTS = 12


def z(p: float) -> float:
    return NormalDist().inv_cdf(p)


def n_two_proportions(p: float, delta: float, alpha: float = 0.05, power: float = 0.8) -> int | None:
    """Per arm, independent outcomes, pooled-variance normal approximation (two-sided)."""
    if not 0 < p < 1 or delta <= 0 or p + delta >= 1:
        return None
    p2 = p + delta
    pb = (p + p2) / 2
    a, b = z(1 - alpha / 2), z(power)
    n = (a * math.sqrt(2 * pb * (1 - pb)) + b * math.sqrt(p * (1 - p) + p2 * (1 - p2))) ** 2 / delta ** 2
    return math.ceil(n)


def icc_binary(groups: list[list[int]]) -> float | None:
    """ANOVA estimator of the intra-cluster correlation for a 0/1 label; clamped at 0 (None if not estimable)."""
    groups = [g for g in groups if g]
    k = len(groups)
    n = sum(len(g) for g in groups)
    if k < 2 or n <= k:
        return None
    mean = sum(sum(g) for g in groups) / n
    msb = sum(len(g) * (sum(g) / len(g) - mean) ** 2 for g in groups) / (k - 1)
    msw = sum(sum((x - sum(g) / len(g)) ** 2 for x in g) for g in groups) / (n - k)
    n0 = (n - sum(len(g) ** 2 for g in groups) / n) / (k - 1)
    den = msb + (n0 - 1) * msw
    if den <= 0:
        return None
    return max(0.0, (msb - msw) / den)


def _labels(rows: list[Row], horizon: str, hit_key: str) -> dict[str, list[int]]:
    by: dict[str, list[int]] = defaultdict(list)
    for r in rows:
        o = _outcome(r, horizon)
        h = ((o or {}).get("first_hit") or {}).get(hit_key)
        if h in ("target", "stop", "neither"):
            by[f"{r['chain']}:{r['token']}"].append(1 if h == "target" else 0)
    return by


def sample_size_review(rows: list[Row], *, horizon: str = "24h", hit_key: str = "t50_s20",
                       delta: float = 0.10, alpha: float = 0.05, power: float = 0.8) -> dict[str, Any]:
    by = _labels(rows, horizon, hit_key)
    labels = [x for g in by.values() for x in g]
    n_rows, n_tok = len(labels), len(by)
    p_obs = sum(labels) / n_rows if n_rows else None
    m = n_rows / n_tok if n_tok else None
    icc = icc_binary(list(by.values()))
    deff = 1 + (m - 1) * icc if m is not None and icc is not None else None
    textbook = n_two_proportions(0.30, delta, alpha, power)
    out: dict[str, Any] = {
        "experimental": True, "label": hit_key, "horizon": horizon,
        "assumption_phase7": {"p": 0.30, "delta": delta, "alpha": alpha, "power": power, "per_arm": textbook,
                              "note": "independent outcomes, independent arms, one comparison"},
        "observed": {"labelled_rows": n_rows, "independent_tokens": n_tok,
                     "hit_rate": None if p_obs is None else round(p_obs, 4),
                     "rows_per_token": None if m is None else round(m, 2),
                     "icc": None if icc is None else round(icc, 4),
                     "design_effect": None if deff is None else round(deff, 3)},
        "by_rate": {},
    }
    a_bonf = alpha / N_VARIANTS
    # absolute and relative effects, at reference rates and at the observed rate
    rates = [0.05, 0.10, 0.20, 0.30] + ([round(p_obs, 4)] if p_obs and 0 < p_obs < 1 else [])
    for p in rates:
        row = {}
        for name, d in (("abs_10pt", 0.10), ("abs_5pt", 0.05), ("rel_50pct", p * 0.5)):
            n = n_two_proportions(p, d, alpha, power)
            nb = n_two_proportions(p, d, a_bonf, power)
            row[name] = {"delta": round(d, 4), "per_arm_independent": n, "per_arm_bonferroni_12": nb,
                         "per_arm_rows_with_deff": None if n is None or deff is None else math.ceil(n * deff)}
        out["by_rate"][str(p)] = row
    out["verdict"] = (
        "The ~330/arm figure only holds for independent outcomes near a 30 % hit rate and one comparison. "
        "Count INDEPENDENT TOKENS (one outcome per token per arm) against 'per_arm_independent'; when several "
        "evaluations of one token are kept, multiply by the design effect. With 12 variants use the Bonferroni "
        "column. At low observed hit rates, an absolute 10-point lift is a very large effect; the relative-50 % "
        "column is the more realistic target and needs far more data.")
    return out


# ---- ML readiness ---------------------------------------------------------------------------------------------
REQUIREMENTS = {
    "independent_labelled_tokens": 1000,       # calibration minimum already used by the project
    "positive_labels": 200,                    # ~10-20 events per candidate feature for a small model
    "span_days": 60,                           # several market weeks
    "regimes_seen": 3,                         # distinct regime labels with >= 50 labelled tokens each
    "held_out_tokens": 200,                    # chronological final split never used for development
    "feature_version_share": 0.9,              # one feature version must dominate (no mixed definitions)
}


def ml_readiness(rows: list[Row], *, horizon: str = "24h", hit_key: str = "t50_s20",
                 pit: dict[str, Any] | None = None) -> dict[str, Any]:
    by = _labels(rows, horizon, hit_key)
    toks = set(by)
    pos = sum(1 for g in by.values() if max(g) == 1)
    times = sorted(r["time"] for r in rows if _outcome(r, horizon))
    span = (times[-1] - times[0]) / timedelta(days=1) if len(times) > 1 else 0.0
    reg: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        if _outcome(r, horizon) and r.get("regime"):
            reg[r["regime"]].add(f"{r['chain']}:{r['token']}")
    regimes = sorted(k for k, v in reg.items() if len(v) >= 50)
    fv: dict[str, int] = defaultdict(int)
    for r in rows:
        fv[str(r.get("feature_version"))] += 1
    top_share = max(fv.values()) / sum(fv.values()) if fv else 0.0
    cut = int(len(times) * 0.8)
    held = {f"{r['chain']}:{r['token']}" for r in rows if _outcome(r, horizon) and len(times) > 1
            and r["time"] >= times[min(cut, len(times) - 1)]}
    have = {"independent_labelled_tokens": len(toks), "positive_labels": pos, "span_days": round(span, 1),
            "regimes_seen": len(regimes), "held_out_tokens": len(held), "feature_version_share": round(top_share, 3)}
    blockers = [f"{k}: {have[k]} < {v}" for k, v in REQUIREMENTS.items() if have[k] < v]
    pit = pit or {}
    if pit.get("ticks_unknown_availability", 0):
        blockers.append(f"point-in-time: {pit['ticks_unknown_availability']} ticks without available_at "
                        "(legacy rows; excluded, but backfill or wait for them to age out)")
    if pit.get("leakage_tests_passed") is False:
        blockers.append("point-in-time leakage tests are not passing")
    return {"experimental": True, "status": "NOT_READY" if blockers else "READY_FOR_OFFLINE_EXPERIMENT",
            "have": have, "requirements": REQUIREMENTS, "blockers": blockers, "regimes": regimes,
            "label": hit_key, "horizon": horizon,
            "never": "No model is trained, fitted or deployed by this project phase; no status enables trading use.",
            "note": "Counts are independent tokens with a COMPLETE outcome; repeated evaluations of a token are one."}
