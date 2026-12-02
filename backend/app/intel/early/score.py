"""Experimental Early Discovery Score (es-1.0.0-exp), Manipulation Risk Score (mr-1.0.0-exp) and the shadow decision.

Neither score is a probability and neither is read by V1 scoring, the paper engine or any live executor. Weights and
thresholds are experimental priors, versioned here, to be replaced only by validated values (VALIDATION in
EARLY_DISCOVERY.md). Every component is 0-100 or None (unavailable); the early score is the weighted mean of the
available components and is None when less than half of the weight is available.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from app.intel.early import EARLY_SCORE_VERSION, RISK_VERSION

WEIGHTS = {"freshness": 0.15, "independent_buyer_growth": 0.20, "smart_money": 0.15, "liquidity_quality": 0.15,
           "accumulation_persistence": 0.15, "activity_acceleration": 0.10, "entry_availability": 0.10}
FRESH_HORIZON_S = 1800.0

RISK_DIMS = ("wash_trading", "coordination", "bundle", "insider_concentration", "deployer", "liquidity",
             "distribution")
RISK_OF_KIND = {"wash_trading": "wash_trading", "self_trading": "wash_trading", "circular_trading": "wash_trading",
                "artificial_volume": "wash_trading", "bundled_launch": "bundle",
                "sniper_concentration": "insider_concentration", "holder_concentration": "insider_concentration",
                "developer_accumulation": "insider_concentration", "coordinated_distribution": "distribution",
                "rapid_liquidity_removal": "liquidity", "liquidity_cycling": "liquidity",
                "liquidity_deterioration": "liquidity", "coordinated_trading": "coordination"}
SEVERITY = {"low": 25.0, "medium": 55.0, "high": 85.0}
THRESHOLDS = {"version": RISK_VERSION, "signal_max_risk": 60.0, "min_risk_confidence": 0.3,
              "min_data_confidence": 0.4, "block_observed_high": ("bundled_launch", "rapid_liquidity_removal",
                                                                  "developer_accumulation")}


def _w(m: dict[str, Any], w: str, feat: str, k: str) -> Any:
    f = (m.get(w) or {}).get(feat) or {}
    return f.get(k) if f.get("available") else None


def _clamp(x: float) -> float:
    return round(max(0.0, min(100.0, x)), 2)


def early_score(*, as_of: datetime, first_seen: datetime | None, momentum: dict[str, Any],
                first_buyers: dict[str, Any], lifecycle: str | None, liquidity_lamports: int | None,
                coverage: float = 1.0) -> dict[str, Any]:
    m = (momentum or {}).get("windows") or {}
    c: dict[str, float | None] = {}
    ev: dict[str, Any] = {}
    if first_seen is not None:
        age = max((as_of - first_seen).total_seconds(), 0.0)
        c["freshness"] = _clamp(100 * (1 - age / FRESH_HORIZON_S))
        ev["age_s"] = round(age, 1)
    else:
        c["freshness"] = None
    ub5, grow1 = _w(m, "300", "buyers", "unique_buyers"), _w(m, "60", "buyers", "buyer_growth")
    ind = _w(m, "300", "independent_flow", "net_groups")
    if ub5 is None:
        c["independent_buyer_growth"] = None
    else:
        c["independent_buyer_growth"] = _clamp(3 * min(ub5, 20) + 2 * max(min(grow1 or 0, 10), -10)
                                               + 2 * max(min(ind or 0, 10), -10))
        ev.update({"unique_buyers_5m": ub5, "buyer_growth_1m": grow1, "net_independent_groups_5m": ind})
    if first_buyers.get("available"):
        sm = first_buyers["smart_money"]["eligible_wallets"]
        ent = first_buyers["independent"]["entities"]
        c["smart_money"] = _clamp(25 * sm) if ent else None
        ev["smart_first_buyers"] = sm
    else:
        c["smart_money"] = None
    if liquidity_lamports is not None:
        sol = liquidity_lamports / 1e9
        c["liquidity_quality"] = _clamp(100 * math.log10(max(sol, 1.0)) / math.log10(85.0))
        ev["liquidity_sol"] = round(sol, 4)
    else:
        c["liquidity_quality"] = None
    ps = _w(m, "300", "persistence", "positive_share")
    c["accumulation_persistence"] = None if ps is None else _clamp(100 * ps)
    acc = _w(m, "60", "volume", "acceleration")
    c["activity_acceleration"] = None if acc is None else _clamp(50 * (acc - 1) + 50)
    if lifecycle is None or lifecycle == "UNKNOWN":
        c["entry_availability"] = None
    else:
        c["entry_availability"] = 0.0 if lifecycle in ("INACTIVE", "LIQUIDITY_DETERIORATION") else \
            50.0 if lifecycle in ("GRADUATING", "DISTRIBUTION") else 100.0
    avail = {k: v for k, v in c.items() if v is not None}
    wsum = sum(WEIGHTS[k] for k in avail)
    score = round(sum(WEIGHTS[k] * v for k, v in avail.items()) / wsum, 2) if wsum >= 0.5 else None
    data_conf = round(wsum * coverage, 4)
    return {"version": EARLY_SCORE_VERSION, "score": score, "components": c, "weights": WEIGHTS,
            "available_weight": round(wsum, 4), "data_confidence": data_conf, "evidence": ev,
            "unavailable": sorted(k for k, v in c.items() if v is None),
            "note": "experimental prior weights; not a probability"}


def risk_score(indicators: list[dict[str, Any]], *, deployer: dict[str, Any] | None, summary: dict[str, Any],
               coverage: float = 1.0) -> dict[str, Any]:
    """indicators: Indicator.__dict__-like dicts (kind, status, severity, confidence). Unknown is not safe."""
    dims: dict[str, float | None] = {d: None for d in RISK_DIMS}
    reasons: list[str] = []
    # a dimension is "known" when its detector had data, even if it found nothing (then 0)
    vol = (summary or {}).get("volume") or {}
    if vol.get("available"):
        dims["wash_trading"] = 0.0
        dims["coordination"] = 0.0
    if ((summary or {}).get("bundle") or {}).get("available"):
        dims["bundle"] = 0.0
    if ((summary or {}).get("concentration") or {}).get("available"):
        dims["insider_concentration"] = 0.0
        dims["distribution"] = 0.0
    if (summary or {}).get("liquidity") is not None:
        dims["liquidity"] = 0.0
    for i in indicators:
        d = RISK_OF_KIND.get(i["kind"])
        if d is None:
            continue
        v = SEVERITY[i["severity"]] * float(i["confidence"]) * (1.0 if i["status"] == "observed" else 0.8)
        dims[d] = max(dims[d] or 0.0, v)
        reasons.append(f"{i['kind']}:{i['severity']}:{i['status']}")
    if deployer is not None and deployer.get("confidence", 0) > 0:
        dims["deployer"] = float(deployer["risk"]) * float(deployer["confidence"]) + \
            30.0 * (1 - float(deployer["confidence"]))
        reasons += [f"deployer:{r}" for r in deployer.get("reasons", [])]
    elif deployer is not None:
        reasons.append("deployer:no_history")
    known = {k: v for k, v in dims.items() if v is not None}
    unknown_share = 1 - len(known) / len(RISK_DIMS)
    uncertainty = round(100 * max(unknown_share, 1 - coverage), 2)
    observed = (0.6 * max(known.values()) + 0.4 * sum(known.values()) / len(known)) if known else 0.0
    score = round(max(observed, 0.5 * uncertainty), 2)     # unknown data raises the floor, never lowers risk
    if unknown_share > 0:
        reasons.append(f"unknown_dimensions:{len(RISK_DIMS) - len(known)}")
    return {"version": RISK_VERSION, "score": score, "confidence": round((1 - unknown_share) * coverage, 4),
            "dimensions": dims, "data_uncertainty": uncertainty, "evidence_coverage": round(1 - unknown_share, 4),
            "reasons": reasons, "thresholds": {k: v for k, v in THRESHOLDS.items() if k != "block_observed_high"}}


def decide(early: dict[str, Any], risk: dict[str, Any], indicators: list[dict[str, Any]], *, min_score: float,
           max_risk: float) -> tuple[str, list[str]]:
    reasons: list[str] = []
    s = early.get("score")
    if s is None:
        reasons.append("early_score_unavailable")
    elif s < min_score:
        reasons.append(f"early_score_below_{min_score:g}")
    if early.get("data_confidence", 0) < THRESHOLDS["min_data_confidence"]:
        reasons.append("low_data_confidence")
    if risk["score"] > max_risk:
        reasons.append(f"risk_above_{max_risk:g}")
    if risk["confidence"] < THRESHOLDS["min_risk_confidence"]:
        reasons.append("risk_unknown")
    for i in indicators:
        if i["status"] == "observed" and i["severity"] == "high" and i["kind"] in THRESHOLDS["block_observed_high"]:
            reasons.append(f"blocked:{i['kind']}")
    if (early.get("components") or {}).get("entry_availability") == 0.0:
        reasons.append("no_entry_available")
    return ("signal" if not reasons else "rejected"), reasons
