"""Lightweight market regime model (Phase 8, §17). Experimental (rg2-1.0.0-exp), interpretable, point in time.

Inputs (only data Sirb already stores; nothing is back-filled or assumed):
* the V1 capture's per-chain regime buckets (median 1h change and share of rising candidates, total volume),
* the SOL / USD series (Smart Money sync) for the native-asset trend and volatility,
* early-discovery launches: launches per hour now vs the previous 24 h, and the share of launches whose outcome
  (known by now) was `died` or `rugged` in the last 24 h (token survival).

Regimes: RISK_ON, RISK_OFF, TRENDING, RANGE_BOUND, HIGH_VOLATILITY, LOW_LIQUIDITY, UNKNOWN. A label needs at least
two independent inputs; otherwise UNKNOWN with the missing inputs listed. Regimes segment research results; the
experimental prior does not change any threshold by regime.
"""

from __future__ import annotations

import math
import statistics
from datetime import datetime
from typing import Any

from app.intel.alpha import REGIME_VERSION

REGIMES = ("RISK_ON", "RISK_OFF", "TRENDING", "RANGE_BOUND", "HIGH_VOLATILITY", "LOW_LIQUIDITY", "UNKNOWN")


def native_stats(series: list[tuple[datetime, float]], as_of: datetime) -> dict[str, Any]:
    pts = [(t, p) for t, p in series if t <= as_of and p and p > 0]
    if len(pts) < 6:
        return {"available": False, "reason": f"{len(pts)} native price points"}
    pts.sort()
    first, last = pts[0][1], pts[-1][1]
    rs = [math.log(b / a) for (_, a), (_, b) in zip(pts, pts[1:]) if a > 0]
    hours = max(1e-9, (pts[-1][0] - pts[0][0]).total_seconds() / 3600)
    sd = statistics.pstdev(rs) if len(rs) >= 3 else None
    per_h = None if sd is None else sd * math.sqrt(len(rs) / hours)
    return {"available": True, "trend_pct": round((last / first - 1) * 100, 3), "hours": round(hours, 2),
            "vol_per_h_pct": None if per_h is None else round(per_h * 100, 3), "n": len(pts)}


def classify(*, chain: str, as_of: datetime, v1_bucket: dict[str, Any] | None, native: dict[str, Any] | None,
             launches_last_h: int | None, launches_avg_h: float | None, died_share_24h: float | None,
             n_outcomes_24h: int = 0, median_liquidity_usd: float | None = None) -> dict[str, Any]:
    ev: dict[str, Any] = {}
    missing: list[str] = []
    votes: list[str] = []
    if v1_bucket and v1_bucket.get("regime") not in (None, "unknown"):
        ev["v1_candidates"] = {k: v1_bucket.get(k) for k in ("regime", "median_change_h1", "share_up_h1",
                                                              "n_candidates")}
        votes.append({"risk_on": "RISK_ON", "risk_off": "RISK_OFF"}.get(v1_bucket["regime"], "RANGE_BOUND"))
    else:
        missing.append("V1 candidate regime bucket")
    if native and native.get("available"):
        ev["native"] = native
        tr, vol = native.get("trend_pct"), native.get("vol_per_h_pct")
        if vol is not None and vol >= 1.5:
            votes.append("HIGH_VOLATILITY")
        elif tr is not None and abs(tr) >= 3:
            votes.append("TRENDING")
        elif tr is not None:
            votes.append("RANGE_BOUND")
    else:
        missing.append("native asset price series")
    if launches_last_h is not None and launches_avg_h:
        ratio = launches_last_h / launches_avg_h
        ev["launch_activity_ratio"] = round(ratio, 3)
        if ratio >= 1.5:
            votes.append("RISK_ON")
        elif ratio <= 0.5:
            votes.append("RISK_OFF")
    else:
        missing.append("launch activity")
    if died_share_24h is not None and n_outcomes_24h >= 20:
        ev["died_or_rugged_share_24h"] = round(died_share_24h, 3)
        ev["outcomes_24h"] = n_outcomes_24h
        if died_share_24h >= 0.97:
            votes.append("RISK_OFF")
    else:
        missing.append("token survival (fewer than 20 known outcomes in 24 h)")
    if median_liquidity_usd is not None:
        ev["median_candidate_liquidity_usd"] = round(median_liquidity_usd, 2)
        if median_liquidity_usd < 10_000:
            votes.append("LOW_LIQUIDITY")
    else:
        missing.append("market liquidity")
    inputs = len(ev)
    if inputs < 2 or not votes:
        label, conf = "UNKNOWN", 0.0
    else:
        priority = ["HIGH_VOLATILITY", "LOW_LIQUIDITY", "RISK_OFF", "RISK_ON", "TRENDING", "RANGE_BOUND"]
        counts = {v: votes.count(v) for v in set(votes)}
        best = max(counts.values())
        label = next(p for p in priority if counts.get(p) == best)
        conf = round(best / len(votes) * min(1.0, inputs / 4), 3)
    return {"chain": chain, "as_of": as_of.isoformat(), "regime": label, "confidence": conf, "votes": votes,
            "evidence": ev, "missing": missing, "version": REGIME_VERSION,
            "use": "research segmentation only (no threshold depends on it in the prior)"}
