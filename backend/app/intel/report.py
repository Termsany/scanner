"""V1 baseline report: measured outcomes of V1 decisions, broken down by the dimensions in the brief.

Only measured data. Each group reports its sample size; a group under MIN_N is marked `insufficient` and its
ratios must not be read as results. Unknown outcomes are counted, never treated as wins or losses.

Label used for the signal-level view (configurable): target +50 % hit before stop -20 % within 24h.
Predicted positive = V1 signalled (score >= 75, the live threshold). Recall / FPR only use events whose negatives
were observed (live research events, weighted by 1 / sampling rate); the legacy reconstruction is excluded from
the headline because it is survivorship-biased (non-signalled tokens were not followed after leaving the filters).
"""

from __future__ import annotations

import statistics
from datetime import datetime, timedelta
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.intel.features import utc
from app.intel.models import FeatureSnapshot, IntelSignalOutcome, MarketRegimeSnapshot, SignalEvent
from app.intel.stats import MIN_N, bootstrap_mean_ci, classification, wilson

SCORE_BANDS = ((0, 50, "<50"), (50, 60, "50-59"), (60, 70, "60-69"), (70, 75, "70-74"), (75, 80, "75-79"),
               (80, 90, "80-89"), (90, 101, "90-100"))


def _band(v: float | None, edges: tuple[tuple[float, float, str], ...]) -> str:
    if v is None:
        return "unknown"
    for lo, hi, name in edges:
        if lo <= v < hi:
            return name
    return "unknown"


AGE = ((0, 60, "<1h"), (60, 360, "1-6h"), (360, 1440, "6-24h"), (1440, 10080, "1-7d"), (10080, 1e12, ">7d"))
LIQ = ((0, 25e3, "<25k"), (25e3, 100e3, "25-100k"), (100e3, 500e3, "100-500k"), (500e3, 1e15, ">500k"))
MCAP = ((0, 100e3, "<100k"), (100e3, 1e6, "100k-1M"), (1e6, 10e6, "1-10M"), (10e6, 1e15, ">10M"))
HOUR = ((0, 6, "00-05"), (6, 12, "06-11"), (12, 18, "12-17"), (18, 24, "18-23"))
LAT = ((0, 60, "<1m"), (60, 300, "1-5m"), (300, 1e12, ">5m"))


def dims(r: dict[str, Any]) -> dict[str, str]:
    f = r.get("features") or {}
    sec_known = f.get("security_providers") is not None
    if not sec_known:
        sec = "unknown"
    elif f.get("is_honeypot") or f.get("cannot_sell_all") or (f.get("n_danger_risks") or 0) > 0:
        sec = "danger"
    elif f.get("is_mintable") is False and f.get("is_freezable") is False:
        sec = "clean"
    else:
        sec = "flags"
    sm = f.get("smart_wallet_hits")
    return {
        "chain": r["chain"],
        "token_age": _band(f.get("token_age_minutes"), AGE),
        "liquidity": _band(f.get("liquidity_usd"), LIQ),
        "market_cap": _band(f.get("market_cap") or f.get("fdv"), MCAP),
        "score_band": _band(r.get("score"), SCORE_BANDS),
        "smart_money": "unknown" if sm is None else ("tracked" if sm > 0 else
                                                     "inferred" if f.get("smart_inferred") else "none"),
        "security": sec,
        "curve_status": f.get("curve_status") or "unknown",
        "time_of_day_utc": _band(f.get("hour_utc"), HOUR),
        "market_regime": r.get("regime") or "unknown",
        "latency": _band(r.get("latency_s"), LAT),
    }


def group_stats(rows: list[dict[str, Any]], horizon: str, hit_key: str) -> dict[str, Any]:
    complete = [r for r in rows if (r["outcomes"].get(horizon) or {}).get("status") == "COMPLETE"]
    unavailable = sum(1 for r in rows if (r["outcomes"].get(horizon) or {}).get("status") in
                      ("DATA_UNAVAILABLE", "EXPIRED"))
    pending = len(rows) - len(complete) - unavailable
    nets = [r["outcomes"][horizon]["net_return_pct"] for r in complete
            if r["outcomes"][horizon].get("net_return_pct") is not None]
    gross = [r["outcomes"][horizon]["gross_return_pct"] for r in complete
             if r["outcomes"][horizon].get("gross_return_pct") is not None]
    hits = [((r["outcomes"][horizon].get("first_hit") or {}).get(hit_key)) for r in complete]
    known = [h for h in hits if h in ("target", "stop", "neither")]
    tgt = sum(1 for h in known if h == "target")
    rugs = sum(1 for r in complete if r["outcomes"][horizon].get("rug"))
    n = len(nets)
    return {
        "n_events": len(rows), "n_complete": len(complete), "n_unavailable": unavailable, "n_pending": pending,
        "insufficient": n < MIN_N,
        "gross_mean_pct": round(statistics.fmean(gross), 4) if gross else None,
        "net_mean_pct": round(statistics.fmean(nets), 4) if nets else None,
        "net_mean_ci": bootstrap_mean_ci(nets) if n >= 2 else None,
        "net_median_pct": round(statistics.median(nets), 4) if nets else None,
        "net_win_rate": round(sum(1 for x in nets if x > 0) / n, 4) if n else None,
        "net_win_rate_ci": wilson(sum(1 for x in nets if x > 0), n) if n else None,
        "target_before_stop_rate": round(tgt / len(known), 4) if known else None,
        "target_before_stop_ci": wilson(tgt, len(known)) if known else None,
        "n_ambiguous": sum(1 for h in hits if h == "ambiguous"),
        "rug_rate": round(rugs / len(complete), 4) if complete else None,
    }


async def load_rows(session: AsyncSession, strategy_ids: tuple[str, ...], start: datetime | None = None,
                    end: datetime | None = None, limit: int = 200_000) -> list[dict[str, Any]]:
    q = select(SignalEvent).where(SignalEvent.strategy_id.in_(strategy_ids))
    if start:
        q = q.where(SignalEvent.signal_time >= start)
    if end:
        q = q.where(SignalEvent.signal_time < end)
    evs = (await session.execute(q.order_by(SignalEvent.signal_time).limit(limit))).scalars().all()
    ids = [e.id for e in evs]
    outs: dict[int, dict[str, Any]] = {}
    for i in range(0, len(ids), 500):
        for o in (await session.execute(select(IntelSignalOutcome).where(
                IntelSignalOutcome.signal_event_id.in_(ids[i:i + 500])))).scalars():
            outs.setdefault(o.signal_event_id, {})[o.horizon] = {
                "status": o.status, "net_return_pct": o.net_return_pct, "gross_return_pct": o.gross_return_pct,
                "first_hit": o.first_hit, "rug": o.rug, "mfe_pct": o.mfe_pct, "mae_pct": o.mae_pct}
    sids = [e.feature_snapshot_id for e in evs if e.feature_snapshot_id]
    snaps: dict[int, Any] = {}
    for i in range(0, len(sids), 500):
        for s in (await session.execute(select(FeatureSnapshot.id, FeatureSnapshot.features,
                                               FeatureSnapshot.available_at, FeatureSnapshot.observed_at,
                                               FeatureSnapshot.score_components)
                                        .where(FeatureSnapshot.id.in_(sids[i:i + 500])))).all():
            snaps[s[0]] = s
    regimes: dict[tuple[str, datetime], str] = {}
    for c, b, g in (await session.execute(select(MarketRegimeSnapshot.chain, MarketRegimeSnapshot.bucket_start,
                                                 MarketRegimeSnapshot.regime))).all():
        regimes[(c, utc(b))] = g
    rows = []
    for e in evs:
        t = utc(e.signal_time)
        s = snaps.get(e.feature_snapshot_id or -1)
        pit = s is not None and utc(s[2]) <= t                                 # point-in-time only
        feats = dict(s[1]) if pit else None
        bucket = t.replace(minute=t.minute - t.minute % 15, second=0, microsecond=0)
        latency = (t - utc(s[3])).total_seconds() if s is not None else None
        rows.append({"id": e.id, "strategy_id": e.strategy_id, "mode": e.mode, "decision": e.decision,
                     "chain": e.chain, "score": e.score, "weight": e.sample_weight, "time": t, "features": feats,
                     "components": dict(s[4] or {}) if pit else None,
                     "regime": regimes.get((e.chain, bucket)), "latency_s": latency, "outcomes": outs.get(e.id, {})})
    return rows


async def baseline_report(session: AsyncSession, *, horizon: str = "24h", target: int = 50, stop: int = 20,
                          start: datetime | None = None, end: datetime | None = None,
                          include_legacy: bool = False) -> dict[str, Any]:
    hit_key = f"t{target}_s{stop}"
    sids = ("v1_baseline", "v1_research") + (("v1_research_legacy",) if include_legacy else ())
    rows = await load_rows(session, sids, start, end)
    v1 = [r for r in rows if r["strategy_id"] == "v1_baseline"]
    by: dict[str, dict[str, Any]] = {}
    for r in rows:
        r["_dims"] = dims(r)
    for dim in ("chain", "token_age", "liquidity", "market_cap", "score_band", "smart_money", "security",
                "curve_status", "time_of_day_utc", "market_regime", "latency"):
        groups: dict[str, list[dict[str, Any]]] = {}
        src = rows if dim == "score_band" else v1      # score bands need the non-signalled events too
        for r in src:
            groups.setdefault(r["_dims"][dim], []).append(r)
        by[dim] = {k: group_stats(v, horizon, hit_key) for k, v in sorted(groups.items())}

    def label(r) -> bool | None:
        o = r["outcomes"].get(horizon) or {}
        if o.get("status") != "COMPLETE":
            return None
        h = (o.get("first_hit") or {}).get(hit_key)
        return None if h in (None, "ambiguous", "unknown") else h == "target"

    live = [r for r in rows if r["strategy_id"] in ("v1_baseline", "v1_research")]
    cls = classification(live, lambda r: r["strategy_id"] == "v1_baseline", label, lambda r: r["weight"] or 1.0,
                         negatives_sampled=any(r["strategy_id"] == "v1_research" for r in live))
    span = (min((r["time"] for r in rows), default=None), max((r["time"] for r in rows), default=None))
    enough = len([r for r in v1 if (r["outcomes"].get(horizon) or {}).get("status") == "COMPLETE"]) >= MIN_N
    return {
        "simulated": False, "measured": True, "horizon": horizon, "label": hit_key,
        "period": [span[0].isoformat() if span[0] else None, span[1].isoformat() if span[1] else None],
        "n_events": len(rows), "n_v1_signals": len(v1), "enough_data": enough,
        "verdict": None if not enough else "see breakdowns",
        "note": ("Not enough measured V1 outcomes for a baseline (need >= %d complete at %s). The pipeline is in "
                 "place; enable INTEL_CAPTURE_ENABLED and INTEL_OUTCOMES_ENABLED to collect." % (MIN_N, horizon))
        if not enough else "Measured outcomes only; groups under %d are marked insufficient." % MIN_N,
        "overall_v1": group_stats(v1, horizon, hit_key),
        "signal_level": cls, "breakdowns": by,
        "costs_assumed_pct_roundtrip": 2.5,
    }
