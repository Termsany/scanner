"""Alpha Scoring V2 dimensions (Phase 8, §11-14). Each dimension is separate, versioned, explainable, pure, and
keeps its raw inputs and component values. Nothing collapses them into one number: the decision gates
(gates.py) read them side by side. Scores are heuristic rankings (0-100). They are NOT probabilities, and data
confidence is NOT the probability of profit.
"""

from __future__ import annotations

import statistics
from typing import Any

from app.intel.alpha import CONFIDENCE_VERSION, OPPORTUNITY_VERSION, RISK_VERSION


def _clip(x: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, x))


def _r(x: float | None, n: int = 1) -> float | None:
    return None if x is None else round(x, n)


# Feature dependencies (documented in ALPHA_SCORING_V2.md): which opportunity components read overlapping
# evidence. smart_money, accumulation and buyer_growth all count wallets buying the same token; organic_demand and
# momentum_quality both read the same order flow. Overlapping components are combined per group (strongest member
# fully, the others at `group_others_share`) instead of being added as if independent.
DEPENDENCIES = {
    "smart_money": ["sm_v2_score (qualified wallets, their quality, consensus)"],
    "accumulation": ["sm_independent_buyers", "sm_persistence_buckets", "independent_net_groups_5m"],
    "buyer_growth": ["buyer_growth_5m", "unique_buyers_5m"],
    "organic_demand": ["organic_share", "imbalance_5m"],
    "momentum_quality": ["imbalance_5m", "persistence_5m", "volume_accel_5m (organic share >= 0.5 only)"],
    "early_discovery": ["early_score (momentum, first buyers, lifecycle)"],
    "liquidity_growth": ["liq_change_since_discovery_pct"],
    "deployer": ["deployer_reputation (point in time)"],
    "freshness": ["freshness.score"],
}


def opportunity(f: dict[str, Any], cfg: dict[str, Any], *, fresh: dict[str, Any],
                indicator_kinds: set[str]) -> dict[str, Any]:
    oc = cfg["opportunity"]
    c: dict[str, float | None] = {k: None for k in oc["weights"]}
    notes: list[str] = []
    c["early_discovery"] = f.get("early_score")
    c["smart_money"] = f.get("sm_v2_score")
    ind, smb, ng = f.get("sm_independent_buyers"), f.get("sm_persistence_buckets"), f.get("independent_net_groups_5m")
    acc = []
    if ind is not None:
        acc.append(_clip(float(ind) * 25))
    if smb is not None:
        acc.append(_clip(float(smb) * 20))
    if ng is not None:
        acc.append(_clip(50 + float(ng) * 10))
    c["accumulation"] = statistics.fmean(acc) if acc else None
    org, imb = f.get("organic_share"), f.get("imbalance_5m")
    artificial = bool(indicator_kinds & {"wash_trading", "self_trading", "circular_trading", "artificial_volume"})
    if org is not None:
        c["organic_demand"] = _clip(org * 100 * (0.5 + 0.5 * max(0.0, imb or 0.0)) * 1.5)
        if artificial:
            c["organic_demand"] = min(c["organic_demand"], 30.0)
            notes.append("artificial volume indicators: organic demand capped at 30")
    bg, ub = f.get("buyer_growth_5m"), f.get("unique_buyers_5m")
    if bg is not None:
        c["buyer_growth"] = _clip(50 + float(bg) * 5)
    lg = f.get("liq_change_since_discovery_pct")
    if lg is not None:
        c["liquidity_growth"] = _clip(50 + float(lg))
    pers, va = f.get("persistence_5m"), f.get("volume_accel_5m")
    mq = []
    if imb is not None:
        mq.append(_clip(50 + imb * 50))
    if pers is not None:
        mq.append(pers * 100)
    if va is not None and (org is None or org >= 0.5) and not artificial:
        mq.append(_clip(min(va, 3.0) / 3.0 * 100))      # volume counts only when it is mostly organic
    elif va is not None:
        notes.append("volume acceleration ignored: volume not shown to be organic")
    c["momentum_quality"] = statistics.fmean(mq) if mq else None
    rep = f.get("deployer_reputation")
    c["deployer"] = rep     # None when there is no history: no history is not bad history
    c["freshness"] = fresh.get("score")
    _ = ub
    w = oc["weights"]
    share = float(oc["group_others_share"])
    used: set[str] = set()
    parts: list[tuple[float, float]] = []
    group_detail = {}
    for g, members in oc["groups"].items():
        known = [(m, c[m]) for m in members if c.get(m) is not None]
        wsum = sum(w[m] for m in members if c.get(m) is not None)
        used |= set(members)
        if not known:
            continue
        top = max(v for _, v in known)
        others = [v for _, v in known if v != top] or []
        val = top if not others else (1 - share) * top + share * statistics.fmean(others)
        val = min(val, top)
        parts.append((val, wsum))
        group_detail[g] = {"members": dict(known), "combined": _r(val), "weight": round(wsum, 3)}
    for k, v in c.items():
        if k in used or v is None:
            continue
        parts.append((float(v), float(w[k])))
    wk = sum(wt for _, wt in parts)
    score = sum(v * wt for v, wt in parts) / wk if wk else None
    coverage = sum(w[k] for k, v in c.items() if v is not None) / sum(w.values())
    return {"score": _r(score), "coverage": round(coverage, 3), "components": {k: _r(v) for k, v in c.items()},
            "groups": group_detail, "weights": w, "notes": notes, "version": OPPORTUNITY_VERSION,
            "calibrated": False}


def smart_money(f: dict[str, Any], sm: dict[str, Any] | None) -> dict[str, Any]:
    if not sm or sm.get("v2_score") is None:
        return {"score": None, "reason": "no Smart Money V2 score", "version": (sm or {}).get("version")}
    acc = sm.get("accumulation") or {}
    return {"score": _r(float(sm["v2_score"])), "components": sm.get("components"),
            "qualified_buyers": acc.get("qualified_buyers"), "independent_buyers": acc.get("independent_buyers"),
            "net_flow_usd": acc.get("net_flow_usd"), "version": sm.get("version"), "calibrated": False}


def liquidity_execution(f: dict[str, Any], ex: dict[str, Any]) -> dict[str, Any]:
    liq = f.get("liquidity_usd")
    lvl = None if liq is None else _clip((len(str(int(max(1.0, liq)))) - 3) * 20)     # $1k=20 ... $10m=100
    trend = None if f.get("liq_change_15m_pct") is None else _clip(50 + f["liq_change_15m_pct"] * 2)
    parts = [(v, wt) for v, wt in ((ex.get("score"), 0.6), (lvl, 0.25), (trend, 0.15)) if v is not None]
    score = sum(v * wt for v, wt in parts) / sum(wt for _, wt in parts) if parts else None
    if ex.get("status") == "INFEASIBLE":
        score = 0.0
    return {"score": _r(score), "components": {"execution": ex.get("score"), "liquidity_level": _r(lvl),
                                               "liquidity_trend": _r(trend)},
            "execution_status": ex.get("status"), "version": ex.get("version")}


# ---- risk (§13) ---------------------------------------------------------------------------------------------------
SEC_KEYS = ("is_honeypot", "is_mintable", "is_freezable", "cannot_sell_all", "owner_can_change_balance",
            "hidden_owner", "transfer_pausable", "buy_tax", "sell_tax", "top10_holders_pct", "lp_locked_pct")


def security_view(snapshot: dict[str, Any] | None, chain: str) -> dict[str, Any]:
    feats = (snapshot or {}).get("features") or {}
    providers = feats.get("security_providers")
    out = {k: feats.get(k) for k in SEC_KEYS}
    out["providers"] = providers
    out["known"] = bool(providers) and providers != "none"
    out["hard_fail"] = (snapshot or {}).get("score_hard_fail")
    out["n_danger_risks"] = feats.get("n_danger_risks")
    out["chain"] = chain
    return out


def hard_failures(sec: dict[str, Any]) -> list[str]:
    """Confirmed security failures. A high opportunity score can never override these."""
    out = []
    if sec.get("hard_fail"):
        out.append(f"v1_hard_fail:{sec['hard_fail']}")
    if sec.get("is_honeypot") is True:
        out.append("honeypot")
    if sec.get("cannot_sell_all") is True:
        out.append("cannot_sell_all")
    if sec.get("owner_can_change_balance") is True:
        out.append("owner_can_change_balance")
    return out


def risk(f: dict[str, Any], cfg: dict[str, Any], *, sec: dict[str, Any], early: dict[str, Any] | None,
         indicators: list[dict[str, Any]], ex: dict[str, Any]) -> dict[str, Any]:
    """Risk is kept apart from opportunity. A dimension is known only when its source had data; unknown dimensions
    raise a floor (data uncertainty) and are never read as safe."""
    rc = cfg["risk"]
    d: dict[str, float | None] = {}
    why: list[str] = []
    if sec.get("known"):
        s = 0.0
        if sec.get("is_mintable") is True:
            s = max(s, 55.0)
            why.append("mint authority active")
        if sec.get("is_freezable") is True:
            s = max(s, 70.0)
            why.append("freeze authority active")
        if sec.get("hidden_owner") is True or sec.get("transfer_pausable") is True:
            s = max(s, 60.0)
        if sec.get("n_danger_risks"):
            s = max(s, min(85.0, 40.0 + 15.0 * float(sec["n_danger_risks"])))
        d["authorities_and_flags"] = s
        bt, st = sec.get("buy_tax"), sec.get("sell_tax")
        d["taxes"] = None if bt is None and st is None else \
            _clip(max(float(bt or 0) / float(rc["max_buy_tax_pct"]), float(st or 0) / float(rc["max_sell_tax_pct"])) * 60)
        top10 = sec.get("top10_holders_pct")
        d["holder_concentration"] = None if top10 is None else _clip(float(top10) / float(rc["top10_high_pct"]) * 60)
        d["honeypot"] = 100.0 if sec.get("is_honeypot") is True else (0.0 if sec.get("is_honeypot") is False else None)
    else:
        for k in ("authorities_and_flags", "taxes", "holder_concentration", "honeypot"):
            d[k] = None
        why.append("security unknown (not treated as safe)")
    liq = f.get("liquidity_usd")
    lch = f.get("liq_change_15m_pct")
    lr = []
    if liq is not None:
        lr.append(_clip(100 - (len(str(int(max(1.0, liq)))) - 3) * 20))
    if lch is not None and lch < 0:
        lr.append(_clip(-lch * 2))
    d["liquidity"] = max(lr) if lr else None
    # manipulation dimensions from the early-discovery detectors (Phase 6). A dimension is known only when its
    # detector had data (then 0 when it found nothing); otherwise it stays unknown.
    edims = (((early or {}).get("risk") or {}).get("dimensions") or {}) if early else {}
    for mine, theirs in (("wash", "wash_trading"), ("coordination", "coordination"), ("bundle", "bundle"),
                         ("insider", "insider_concentration"), ("distribution", "distribution"),
                         ("liquidity_manipulation", "liquidity")):
        v = edims.get(theirs)
        d[mine] = None if v is None else float(v)
    for i in indicators:
        why.append(f"{i.get('kind')} ({i.get('status')}, {i.get('severity')})")
    dep_r, dep_c = f.get("deployer_risk"), f.get("deployer_confidence")
    d["deployer"] = None if dep_r is None else float(dep_r) * (dep_c if dep_c is not None else 0.0) + \
        30.0 * (1 - (dep_c if dep_c is not None else 0.0))
    smp = f.get("sm_selling_pressure")
    if smp is not None:
        d["distribution"] = max(d.get("distribution") or 0.0, float(smp) * 70)
    d["execution"] = {"INFEASIBLE": 100.0, "MARGINAL": 50.0, "FEASIBLE": 10.0}.get(ex.get("status") or "")
    known = {k: v for k, v in d.items() if v is not None}
    unknown = sorted(k for k, v in d.items() if v is None)
    uncertainty = len(unknown) / len(d)
    if known:
        mx, mean = max(known.values()), statistics.fmean(known.values())
        base = 0.6 * mx + 0.4 * mean
    else:
        base = 0.0
    floor = float(rc["unknown_floor_share"]) * uncertainty * 100
    score = max(base, floor)
    hard = hard_failures(sec)
    if hard:
        score = 100.0
    return {"score": _r(score), "dimensions": {k: _r(v) for k, v in d.items()}, "unknown": unknown,
            "data_uncertainty": round(uncertainty, 3), "hard_failures": hard, "reasons": why,
            "security_known": bool(sec.get("known")), "version": RISK_VERSION, "calibrated": False}


# ---- data confidence (§14) -----------------------------------------------------------------------------------------
def data_confidence(f: dict[str, Any], cfg: dict[str, Any], *, sec: dict[str, Any], ex: dict[str, Any],
                    ctx_counts: dict[str, Any]) -> dict[str, Any]:
    """Evidence quality, 0-1. Not the probability of profit. Missing critical evidence caps it."""
    cc = cfg["confidence"]
    ma = cc["max_age_s"]
    factors: dict[str, float | None] = {}
    low: list[str] = []

    def age_factor(age: float | None, limit: float) -> float | None:
        if age is None:
            return None
        return 1.0 if age <= limit else max(0.0, 1 - (age - limit) / (3 * limit))

    critical = {"price": f.get("price_now_usd") is not None, "liquidity": f.get("liquidity_usd") is not None,
                "security": bool(sec.get("known"))}
    want = ["price_now_usd", "liquidity_usd", "ret_5m_pct", "vol_15m_pct", "sell_pressure", "volume_accel_5m",
            "imbalance_5m", "persistence_5m", "sm_v2_score", "early_score", "organic_share", "buyer_growth_5m"]
    factors["completeness"] = sum(1 for k in want if f.get(k) is not None) / len(want)
    fr = [x for x in (age_factor(f.get("snapshot_age_s"), ma["market"]), age_factor(f.get("tick_age_s"), ma["ticks"]),
                      age_factor(f.get("early_age_s"), ma["early"])) if x is not None]
    factors["freshness"] = max(fr) if fr else None
    factors["security_coverage"] = 0.0 if not sec.get("known") else \
        min(1.0, 0.6 + 0.2 * len(str(sec.get("providers") or "").split(","))) * \
        (age_factor(f.get("security_age_s"), ma["security"]) or 0.5)
    cov = f.get("coverage")
    factors["stream_coverage"] = float(cov) if cov is not None else None
    factors["tick_resolution"] = {"tick": 1.0, "snapshot": 0.6}.get(f.get("resolution"), 0.2)
    n_pts = f.get("n_price_points_1h") or 0
    factors["sample_size"] = min(1.0, n_pts / 12)
    sm_age = age_factor(f.get("sm_age_s"), ma["smart_money"])
    factors["wallet_eligibility"] = None if f.get("sm_v2_score") is None else (sm_age or 0.5)
    factors["cluster_confidence"] = ctx_counts.get("cluster_confidence")
    factors["provider_agreement"] = ctx_counts.get("source_agreement")
    factors["quote_availability"] = {"quote": 1.0, "curve_reserves": 0.9, "reported_liquidity": 0.5}.get(
        ex.get("basis") or "", 0.0)
    known = {k: v for k, v in factors.items() if v is not None}
    value = statistics.fmean(known.values()) if known else 0.0
    missing_critical = [k for k, ok in critical.items() if not ok]
    if missing_critical:
        value = min(value, float(cc["cap_if_missing_critical"]))
        low.append("missing critical evidence: " + ", ".join(missing_critical))
    for k, v in known.items():
        if v < 0.5:
            low.append(f"{k} {v:.2f}")
    for k in sorted(set(factors) - set(known)):
        low.append(f"{k} unknown")
    return {"value": round(value, 3), "factors": {k: (None if v is None else round(v, 3)) for k, v in factors.items()},
            "missing_critical": missing_critical, "low_reasons": low, "version": CONFIDENCE_VERSION,
            "note": "evidence quality, not a probability of profit"}
