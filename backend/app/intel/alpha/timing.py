"""Entry Timing Intelligence (Phase 8, §4, §6-8, §10): price extension, freshness and decay, breakout / pullback
detectors and the Entry Timing Score. Experimental (et-1.0.0-exp). Pure functions of point-in-time features.

Opportunity quality and entry quality are different questions: a strong token can already be too expensive, too
illiquid, too volatile or too late. This module answers only the second one.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from app.intel.alpha import TIMING_VERSION
from app.intel.alpha.config import age_bucket


def _clip(x: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, x))


def _r(x: float | None, n: int = 2) -> float | None:
    return None if x is None else round(x, n)


# ---- extension / late entry (§7) ------------------------------------------------------------------------------
def extension(f: dict[str, Any], cfg: dict[str, Any], *, chain: str, regime: str | None = None) -> dict[str, Any]:
    """How far price has run from its reference, in units of the volatility a token of this age normally shows,
    plus non-price signs of a late entry. 0 = not extended, 100 = very extended. No fixed percentage: a +60 % move
    is ordinary for a 10-minute-old curve token and extreme for a day-old pool."""
    ec = cfg["extension"]
    refs = [r for r in (f.get("ret_since_discovery_pct"), f.get("ret_since_smart_entry_pct")) if r is not None]
    ret = max(refs) if refs else None          # from the earlier (cheaper) of the two references
    if ret is None:
        ret = f.get("ret_1h_pct")
        basis = "ret_1h (no discovery / smart-entry reference)"
    else:
        basis = "since discovery / first qualified entry"
    bucket = age_bucket(f.get("age_s")) or "1h-6h"
    floor = float(ec["min_vol_pct"].get(bucket, 8.0))
    vol = f.get("vol_15m_pct")
    v15 = max(floor, vol) if vol is not None else floor
    elapsed = next((float(v) for v in (f.get("since_discovery_s"), f.get("since_smart_entry_s"))
                    if v is not None and v > 0), 900.0)
    # expected move over the holding window grows with sqrt(time) (random-walk scaling), capped at 6 h
    expected = v15 * math.sqrt(max(1.0, min(elapsed, 6 * 3600)) / 900)
    comps: dict[str, Any] = {}
    reasons: list[str] = []
    if ret is None:
        z = None
    else:
        z = ret / expected if expected > 0 and math.isfinite(ret) else None
    comps["volatility_units"] = _r(z)
    price_part = None if z is None else _clip(z / float(ec["z_full"]) * 100)
    # liquidity-adjusted: price up much more than liquidity grew -> a thin book moved it
    lg = f.get("liq_change_since_discovery_pct")
    liq_part = None
    if ret is not None and lg is not None and ret > 0:
        liq_part = _clip((ret - max(0.0, lg)) / max(ret, 1e-9) * 100)
        comps["price_vs_liquidity_growth"] = _r(liq_part)
    exhaustion = None
    va, bg = f.get("volume_accel_5m"), f.get("buyer_growth_5m")
    if va is not None:
        exhaustion = _clip((1.0 - min(va, 1.0)) * 100) if va < 1.0 else 0.0
        if bg is not None and bg <= 0:
            exhaustion = _clip(exhaustion + 20)
        comps["buy_side_exhaustion"] = _r(exhaustion)
    smart_selling = None
    if f.get("sm_selling_pressure") is not None:
        smart_selling = _clip(float(f["sm_selling_pressure"]) * 100)
        comps["qualified_wallet_selling"] = _r(smart_selling)
    late_retail = None
    ms, ub, nf = f.get("median_trade_sol_5m"), f.get("unique_buyers_5m"), f.get("sm_net_flow_usd")
    if ms is not None and ub is not None:
        late_retail = 60.0 if (ms < 0.2 and ub >= 15 and (nf is None or nf <= 0)) else 0.0
        comps["late_retail_concentration"] = late_retail
    parts = [(price_part, 0.5), (liq_part, 0.15), (exhaustion, 0.15), (smart_selling, 0.1), (late_retail, 0.1)]
    known = [(v, w) for v, w in parts if v is not None]
    if not known or price_part is None:
        return {"score": None, "basis": basis, "components": comps, "reasons": ["no price reference"],
                "version": TIMING_VERSION, "expected_move_pct": _r(expected)}
    score = sum(v * w for v, w in known) / sum(w for _, w in known)
    if price_part >= 75:
        reasons.append("price far above its reference for this age and volatility")
    if exhaustion and exhaustion >= 50:
        reasons.append("buy side fading")
    if smart_selling and smart_selling >= 50:
        reasons.append("qualified wallets selling")
    return {"score": _r(score, 1), "basis": basis, "return_pct": _r(ret), "expected_move_pct": _r(expected),
            "age_bucket": bucket, "chain": chain, "regime": regime, "components": comps, "reasons": reasons,
            "version": TIMING_VERSION}


# ---- freshness and decay (§6) ---------------------------------------------------------------------------------
TERMINAL = ("EXPIRED", "INVALIDATED")


def freshness(f: dict[str, Any], cfg: dict[str, Any], *, as_of: datetime, prior: dict[str, Any] | None,
              phase: str, risk: float | None, exec_status: str | None) -> dict[str, Any]:
    """FRESH / WEAKENING / STALE / INVALIDATED for the evidence behind an opportunity, and for a signal that already
    exists (`prior`: status, created_at, price_usd, liquidity_usd, phase, risk, exec_status, expires_at,
    terminal_at).

    * An active signal past its `expires_at` is STALE (the lifecycle then records EXPIRED).
    * A signal that already ended (EXPIRED / INVALIDATED) is never revived: the opportunity can only be FRESH again
      when its newest evidence is younger than the end of that signal; otherwise it is STALE with the reason
      "no fresh evidence since the previous signal ended".
    * Timestamps after `as_of` are invalid input and never make a signal look fresher."""
    fc = cfg["freshness"]
    ages = {k: f.get(k) for k in ("sm_age_s", "early_age_s", "snapshot_age_s", "tick_age_s")}
    known = [float(v) for v in ages.values() if v is not None and float(v) >= 0]
    evidence_age = min(known) if known else None
    reasons: list[str] = []
    out: dict[str, Any] = {"evidence_age_s": _r(evidence_age, 0), "ages_s": ages,
                           "smart_activity_age_s": f.get("since_smart_entry_s"), "version": TIMING_VERSION}
    if evidence_age is None:
        out.update(state="STALE", score=0.0, decay=0.0, reasons=["no dated evidence"])
        return out
    if evidence_age > float(fc["evidence_max_age_s"]):
        reasons.append(f"newest evidence {evidence_age:.0f}s old")
    active = bool(prior) and prior.get("created_at") is not None and prior.get("status") not in TERMINAL
    ended = bool(prior) and prior.get("status") in TERMINAL
    sig_age = None
    drift = liq_ch = None
    invalid: list[str] = []
    expired = False
    if ended:
        end = prior.get("terminal_at")
        since_end = None if end is None else (as_of - end).total_seconds()
        out.update(previous_signal=prior.get("status"), previous_ended_s=_r(since_end, 0))
        if since_end is None or since_end < 0 or evidence_age >= since_end:
            reasons.append("no fresh evidence since the previous signal ended")
            out.update(state="STALE", score=0.0, decay=0.0, reasons=reasons)
            return out
    if active:
        created = prior["created_at"]
        sig_age = (as_of - created).total_seconds()
        if sig_age < 0:            # a signal from after as_of: not visible at as_of, never used
            sig_age = None
            active = False
    if active:
        p0, p1 = _num(prior.get("price_usd")), _num(f.get("price_now_usd"))
        if p0 and p1 and p0 > 0:
            drift = (p1 / p0 - 1) * 100
        l0, l1 = _num(prior.get("liquidity_usd")), _num(f.get("liquidity_usd"))
        if l0 and l1 is not None and l0 > 0:
            liq_ch = (l1 / l0 - 1) * 100
        if drift is not None and drift > float(fc["max_drift_pct"]):
            invalid.append(f"price drifted {drift:+.1f}% since the signal")
        if liq_ch is not None and liq_ch <= float(fc["invalidate_liq_drop_pct"]):
            invalid.append(f"liquidity {liq_ch:+.1f}% since the signal")
        if phase in ("DISTRIBUTION", "LIQUIDITY_DETERIORATION") and prior.get("phase") != phase:
            invalid.append(f"phase changed to {phase}")
        if prior.get("exec_status") in ("FEASIBLE", "MARGINAL") and exec_status == "INFEASIBLE":
            invalid.append("execution route no longer feasible")
        r0 = _num(prior.get("risk"))
        if r0 is not None and risk is not None and risk - r0 >= float(fc["invalidate_risk_rise"]):
            invalid.append(f"manipulation risk +{risk - r0:.0f}")
        exp = prior.get("expires_at")
        expired = exp is not None and as_of >= exp
        out.update(signal_age_s=_r(sig_age, 0), drift_pct=_r(drift), liquidity_change_pct=_r(liq_ch),
                   phase_then=prior.get("phase"), risk_then=r0, exec_then=prior.get("exec_status"),
                   expires_at=exp.isoformat() if exp is not None else None, expired=expired)
    age_ref = sig_age if sig_age is not None else evidence_age
    decay = 0.5 ** (max(0.0, age_ref) / max(1.0, float(fc["half_life_s"])))
    if invalid:
        state = "INVALIDATED"
        reasons += invalid
    elif expired:
        state = "STALE"
        reasons.append("signal expired")
    elif age_ref > float(fc["stale_s"]) or evidence_age > float(fc["evidence_max_age_s"]):
        state = "STALE"
    elif age_ref > float(fc["fresh_s"]) or (drift is not None and drift > float(fc["max_drift_pct"]) / 2):
        state = "WEAKENING"
    else:
        state = "FRESH"
    score = 0.0 if state in ("INVALIDATED", "STALE") else _clip(decay * 100)
    out.update(state=state, score=_r(score, 1), decay=_r(decay, 4), reasons=reasons)
    return out


def _num(v: Any) -> float | None:
    from app.intel.alpha.features import num

    return num(v)


# ---- breakout and pullback detectors (§8) --------------------------------------------------------------------
def detectors(f: dict[str, Any], *, phase: str, prior_phase: str | None, ext: float | None,
              indicator_kinds: set[str]) -> list[dict[str, Any]]:
    """Research-only detections. Each needs evidence beyond price; with only chart prices a detector reports
    `detected: false` with reason "price-only evidence"; missing tick data lowers confidence."""
    res = {"tick": 1.0, "snapshot": 0.6}.get(f.get("resolution"), 0.4)
    out: list[dict[str, Any]] = []

    def add(kind: str, cond: bool | None, support: dict[str, Any], base: float, price_ok: bool) -> None:
        sup = {k: v for k, v in support.items() if v is not None}
        if cond is None:
            out.append({"kind": kind, "detected": False, "reason": "inputs missing",
                        "missing": sorted(k for k, v in support.items() if v is None)})
            return
        if cond and not sup:
            out.append({"kind": kind, "detected": False, "reason": "price-only evidence"})
            return
        conf = round(base * res * (len(sup) / max(1, len(support))), 3) if cond else 0.0
        out.append({"kind": kind, "detected": bool(cond and price_ok), "confidence": conf, "support": sup,
                    "missing": sorted(k for k, v in support.items() if v is None)})

    va, bg, imb = f.get("volume_accel_5m"), f.get("buyer_growth_5m"), f.get("imbalance_5m")
    lch, org, nf = f.get("liq_change_15m_pct"), f.get("organic_share"), f.get("sm_net_flow_usd")
    rate, prev = f.get("trade_rate_per_s"), f.get("trade_rate_prev_n")
    dd, r5 = f.get("drawdown_from_high_pct"), f.get("ret_5m_pct")
    is_bo = phase == "BREAKOUT"
    add("accumulation_breakout", is_bo and prior_phase in ("EARLY_ACCUMULATION", "CONFIRMED_ACCUMULATION",
                                                           "PRE_BREAKOUT", "REACCUMULATION"),
        {"volume_accel": va, "buyer_growth": bg, "smart_net_flow_usd": nf}, 0.85, True)
    add("liquidity_supported_breakout", is_bo and (lch is not None and lch >= 0) and (org is None or org >= 0.5),
        {"liquidity_change_15m_pct": lch, "organic_share": org}, 0.85, True)
    failed = prior_phase == "BREAKOUT" and dd is not None and dd <= -8 and (va is None or va < 1.0)
    add("failed_breakout", failed if dd is not None else None, {"volume_accel": va, "imbalance": imb}, 0.8, True)
    add("healthy_pullback", phase == "HEALTHY_PULLBACK",
        {"sell_pressure": f.get("sell_pressure"), "liquidity_change_15m_pct": lch,
         "smart_selling_pressure": f.get("sm_selling_pressure")}, 0.75, True)
    add("reaccumulation", phase == "REACCUMULATION",
        {"persistence": f.get("persistence_5m"), "smart_net_flow_usd": nf,
         "net_independent_groups": f.get("independent_net_groups_5m")}, 0.75, True)
    add("distribution_after_breakout", phase == "DISTRIBUTION" and prior_phase in ("BREAKOUT", "OVEREXTENDED"),
        {"smart_selling_pressure": f.get("sm_selling_pressure"), "sell_pressure": f.get("sell_pressure"),
         "coordinated": True if "coordinated_distribution" in indicator_kinds else None}, 0.8, True)
    arr = None if rate is None or prev is None else (rate * 300) / max(1, prev)
    add("momentum_exhaustion", (ext is not None and ext >= 60 and ((va is not None and va < 0.7) or
                                                                     (arr is not None and arr < 0.7)))
        if ext is not None else None, {"volume_accel": va, "trade_arrival_ratio": _r(arr)}, 0.8, True)
    _ = r5
    return out


# ---- Entry Timing Score (§10) ----------------------------------------------------------------------------------
def entry_score(f: dict[str, Any], cfg: dict[str, Any], *, phase: dict[str, Any], ext: dict[str, Any],
                fresh: dict[str, Any], execution: dict[str, Any], data_confidence: float) -> dict[str, Any]:
    ec = cfg["entry"]
    pv = ec["phase_value"].get(phase["phase"])
    comps: dict[str, float | None] = {
        "freshness": fresh.get("score"),
        "phase": None if pv is None else pv * (0.5 + 0.5 * phase.get("confidence", 0)),
        "persistence": None,
        "extension": None if ext.get("score") is None else 100 - ext["score"],
        "liquidity_support": None,
        "execution": execution.get("score"),
        "distribution": None,
    }
    pers = [v for v in (f.get("persistence_5m"), (min(1.0, (f.get("sm_persistence_buckets") or 0) / 4)
                                                  if f.get("sm_persistence_buckets") is not None else None))
            if v is not None]
    if pers:
        comps["persistence"] = max(pers) * 100
    lch = f.get("liq_change_15m_pct")
    if lch is not None:
        comps["liquidity_support"] = _clip(50 + lch * 2.5)
    dist = [v for v in ((f.get("sm_selling_pressure") or 0) * 100 if f.get("sm_selling_pressure") is not None
                        else None, min(100.0, (f.get("sell_pressure") or 0) * 50)
                        if f.get("sell_pressure") is not None else None) if v is not None]
    if dist:
        comps["distribution"] = 100 - max(dist)
    w = ec["weights"]
    known = {k: v for k, v in comps.items() if v is not None}
    wk = sum(w[k] for k in known)
    raw = sum(w[k] * v for k, v in known.items()) / wk if wk else None
    total_w = sum(w.values())
    coverage = wk / total_w if total_w > 0 else 0.0
    # data confidence caps the score: thin evidence cannot produce a confident-looking entry
    score = None if raw is None else min(raw, 40 + 60 * data_confidence)
    cls, why = classify(score, coverage, phase["phase"], ext.get("score"), fresh["state"], execution.get("status"),
                        ec)
    return {"score": _r(score, 1), "raw": _r(raw, 1), "coverage": _r(coverage, 3),
            "components": {k: _r(v, 1) for k, v in comps.items()}, "weights": w, "class": cls, "reasons": why,
            "version": TIMING_VERSION, "label": "research classification, not a trading instruction"}


def classify(score: float | None, coverage: float, phase: str, ext: float | None, fresh: str,
             exec_status: str | None, ec: dict[str, Any]) -> tuple[str, list[str]]:
    """Research classification of the entry. Order: data coverage, hard "no" (inactive, distribution, liquidity
    deterioration, invalidated, infeasible), lateness (price extension needs no phase: a far-extended entry is late
    whatever the phase), then the phase-dependent classes. Never a trading instruction."""
    if score is None or coverage < float(ec.get("min_coverage", 0.5)):
        return "INSUFFICIENT_DATA", [f"entry evidence coverage {coverage:.0%}" if score is not None else
                                     "no entry score"]
    if phase == "INACTIVE":
        return "REJECT", ["phase INACTIVE (no recent trading)"]
    if phase in ("DISTRIBUTION", "LIQUIDITY_DETERIORATION") or fresh == "INVALIDATED" or exec_status == "INFEASIBLE":
        return "REJECT", [f"phase {phase}" if phase in ("DISTRIBUTION", "LIQUIDITY_DETERIORATION") else
                          "signal invalidated" if fresh == "INVALIDATED" else "execution infeasible"]
    if (ext is not None and ext >= float(ec["too_late_extension"])) or phase == "EXHAUSTION":
        return "TOO_LATE", [f"extension {ext}" if ext is not None and ext >= float(ec["too_late_extension"])
                            else f"phase {phase}"]
    if phase == "OVEREXTENDED" or (ext is not None and ext >= float(ec["pullback_extension"])):
        return "WAIT_FOR_PULLBACK", [f"extension {ext}, phase {phase}"]
    if phase == "UNKNOWN":
        return "INSUFFICIENT_DATA", ["phase unknown"]
    if fresh == "STALE":
        return "WATCH", ["evidence stale"]
    if score >= float(ec["enter_min"]) and phase in ("CONFIRMED_ACCUMULATION", "PRE_BREAKOUT", "HEALTHY_PULLBACK",
                                                     "REACCUMULATION", "EARLY_ACCUMULATION", "BREAKOUT"):
        if phase == "EARLY_ACCUMULATION" and score < float(ec["enter_min"]) + 10:
            return "WAIT_FOR_CONFIRMATION", ["early accumulation not yet confirmed"]
        return "ENTER_CANDIDATE", [f"entry score {score:.0f} in phase {phase}"]
    if score >= float(ec["watch_min"]):
        return ("WAIT_FOR_CONFIRMATION" if phase == "EARLY_ACCUMULATION" else "WATCH"),             [f"entry score {score:.0f}"]
    return "REJECT", [f"entry score {score:.0f} below {ec['watch_min']}"]
