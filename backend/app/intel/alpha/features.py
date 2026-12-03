"""Point-in-time inputs of one candidate (Ctx) and the Entry Timing features derived from them (pure, no I/O).

Every input in Ctx was available at `as_of` (the loader filters on available_at / observed_at / detected_at <=
as_of). Prices in `price_path` are chart prices (DexScreener snapshots, price observations, tick prices in USD):
they describe the market, they are never treated as an executable price (see execution.py).

A feature that cannot be computed is None, and the reason is listed in `missing`; nothing is filled in.

Defensive point-in-time guard (independent of the loader): `build` drops every observation stamped after `as_of`,
every non-finite or non-positive price, and duplicate observations (same timestamp and source), and records how
many it dropped in `f["dropped"]`. A context timestamp after `as_of` (a creation, discovery or score time from the
future) is rejected as invalid input, never clamped to "age 0".
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from app.intel.alpha import FEATURE_VERSION


@dataclass
class Ctx:
    chain: str
    token: str
    as_of: datetime
    created_at: datetime | None = None
    pool_created_at: datetime | None = None
    first_trade_at: datetime | None = None
    discovered_at: datetime | None = None
    discovery_sources: list[str] = field(default_factory=list)
    first_smart_entry_at: datetime | None = None
    price_path: list[tuple[datetime, float, str]] = field(default_factory=list)      # (ts, usd, source)
    liq_path: list[tuple[datetime, float]] = field(default_factory=list)             # (ts, usd)
    snapshot: dict[str, Any] | None = None        # latest V1 feature snapshot: features + score fields
    snapshot_at: datetime | None = None
    security_at: datetime | None = None
    early: dict[str, Any] | None = None           # latest early-discovery token score row
    early_at: datetime | None = None
    sm: dict[str, Any] | None = None              # latest Smart Money V2 token score row
    sm_at: datetime | None = None
    indicators: list[dict[str, Any]] = field(default_factory=list)     # manipulation indicators (latest per kind)
    curve: dict[str, Any] | None = None           # latest curve state: real_sol_lamports, price_native, ts
    sol_usd: float | None = None
    quote: dict[str, Any] | None = None           # read-only executable quote, if one was fetched
    gaps: list[tuple[datetime, datetime | None]] = field(default_factory=list)
    regime: dict[str, Any] | None = None
    prior: dict[str, Any] | None = None           # the active research signal for this token, if any
    last_tick_at: datetime | None = None
    ticks_unknown_availability: int = 0           # pre-Phase-9 ticks without available_at: left out, counted
    coverage: float | None = None                 # share of the last 15 minutes the streams covered


def num(v: Any) -> float | None:
    """A finite float, or None. Rejects NaN, +-Infinity, booleans and anything that is not a number."""
    if v is None or isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError, ArithmeticError):
        return None
    return x if math.isfinite(x) else None


def _age(as_of: datetime, t: datetime | None) -> float | None:
    """Seconds from t to as_of. None when t is unknown or lies after as_of (future information is never used)."""
    if t is None:
        return None
    d = (as_of - t).total_seconds()
    return None if d < 0 else d


def _ret(a: float | None, b: float | None) -> float | None:
    a, b = num(a), num(b)
    if a is None or b is None or a <= 0 or b < 0:
        return None
    return round((b / a - 1) * 100, 4)


def clean_path(path: list[tuple[datetime, Any, str]], as_of: datetime) -> tuple[list[tuple[datetime, float, str]], int]:
    """Point-in-time, finite, positive, de-duplicated, time-ordered price path. Returns (path, n_dropped)."""
    out: dict[tuple[datetime, str], float] = {}
    dropped = 0
    for ts, p, src in path:
        x = num(p)
        if ts is None or ts > as_of or x is None or x <= 0:
            dropped += 1
            continue
        if (ts, src) in out:
            dropped += 1
        out[(ts, src)] = x
    return sorted(((ts, x, src) for (ts, src), x in out.items()), key=lambda r: (r[0], r[2])), dropped


def price_at(path: list[tuple[datetime, float, str]], t: datetime, *, max_gap_s: float | None = None) -> float | None:
    """Last price at or before t (point in time)."""
    best = None
    for ts, p, _ in path:
        if ts <= t:
            best = (ts, p)
        else:
            break
    if best is None:
        return None
    if max_gap_s is not None and (t - best[0]).total_seconds() > max_gap_s:
        return None
    return best[1]


def price_after(path: list[tuple[datetime, float, str]], t: datetime, until: datetime, within_s: float
                ) -> float | None:
    """First price at or after t (and before `until`, the evaluation time), within `within_s`: the price the
    market showed when an event (discovery, first smart entry) happened."""
    for ts, p, _ in path:
        if ts >= t and ts <= until:
            return p if (ts - t).total_seconds() <= within_s else None
    return None


def _w(early: dict[str, Any] | None, w: str, *keys: str) -> Any:
    cur: Any = ((early or {}).get("features") or {}).get("windows", {}).get(w)
    for k in keys:
        if not isinstance(cur, dict):
            return None
        if cur.get("available") is False:
            return None
        cur = cur.get(k)
    return cur


def realized_vol_pct(path: list[tuple[datetime, float, str]], since: datetime, until: datetime
                     ) -> tuple[float | None, int]:
    """Std-dev of log returns between consecutive points in [since, until], scaled to a per-15-minute move (%).
    `until` is the evaluation time: points after it are never read."""
    pts = sorted((ts, p) for ts, p, _ in path if since <= ts <= until and p > 0)
    if len(pts) < 4:
        return None, len(pts)
    rs, dts = [], []
    for (t0, p0), (t1, p1) in zip(pts, pts[1:]):
        dt = (t1 - t0).total_seconds()
        if dt <= 0:
            continue
        rs.append(math.log(p1 / p0))
        dts.append(dt)
    if len(rs) < 3:
        return None, len(pts)
    mean_dt = statistics.fmean(dts)
    sd = statistics.pstdev(rs)
    per_15m = sd * math.sqrt(900 / mean_dt) if mean_dt > 0 else None
    return (round(per_15m * 100, 4) if per_15m is not None else None), len(pts)


def build(ctx: Ctx) -> dict[str, Any]:
    """All Entry Timing features as of ctx.as_of."""
    t = ctx.as_of
    snap = (ctx.snapshot or {}).get("features") or {}
    missing: dict[str, str] = {}
    invalid: list[str] = []
    f: dict[str, Any] = {"version": FEATURE_VERSION, "as_of": t.isoformat()}

    def put(name: str, value: Any, why: str = "not available") -> None:
        if value is not None and not isinstance(value, str):
            x = num(value)
            if x is None:
                invalid.append(name)
                why = "invalid value (NaN, Infinity or not a number)"
            value = None if x is None else (int(x) if isinstance(value, int) and not isinstance(value, bool) else x)
        f[name] = value
        if value is None:
            missing[name] = why

    for name, ts in (("created_at", ctx.created_at), ("pool_created_at", ctx.pool_created_at),
                     ("first_trade_at", ctx.first_trade_at), ("discovered_at", ctx.discovered_at),
                     ("first_smart_entry_at", ctx.first_smart_entry_at), ("snapshot_at", ctx.snapshot_at),
                     ("security_at", ctx.security_at), ("early_at", ctx.early_at), ("sm_at", ctx.sm_at),
                     ("last_tick_at", ctx.last_tick_at)):
        if ts is not None and ts > t:
            invalid.append(f"{name} after as_of")

    created = ctx.created_at or ctx.pool_created_at
    put("age_s", _age(t, created), "creation time unknown")
    put("since_pool_s", _age(t, ctx.pool_created_at), "pool creation time unknown")
    put("since_first_trade_s", _age(t, ctx.first_trade_at), "first trade unknown")
    put("since_discovery_s", _age(t, ctx.discovered_at), "discovery time unknown")
    put("since_smart_entry_s", _age(t, ctx.first_smart_entry_at), "no qualified smart-wallet entry")

    path, dropped_px = clean_path(ctx.price_path, t)
    p_now = price_at(path, t, max_gap_s=900)
    put("price_now_usd", p_now, "no chart price within 15 minutes")
    last_pt = max((ts for ts, _, _ in path if ts <= t), default=None)
    put("price_age_s", _age(t, last_pt), "no chart price")
    p_disc = price_after(path, ctx.discovered_at, t, 600) if ctx.discovered_at else None
    put("ret_since_discovery_pct", _ret(p_disc, p_now), "no price at discovery")
    p_sm = price_after(path, ctx.first_smart_entry_at, t, 600) if ctx.first_smart_entry_at else None
    put("ret_since_smart_entry_pct", _ret(p_sm, p_now), "no price at the first qualified entry")
    for name, sec in (("ret_5m_pct", 300), ("ret_15m_pct", 900), ("ret_1h_pct", 3600)):
        put(name, _ret(price_at(path, t - timedelta(seconds=sec), max_gap_s=sec), p_now),
            f"no chart price {sec // 60} minutes earlier")
    if f.get("ret_5m_pct") is None and num(snap.get("price_change_m5")) is not None:
        f["ret_5m_pct"] = num(snap["price_change_m5"])
        f["ret_5m_source"] = "dexscreener_change"
        missing.pop("ret_5m_pct", None)
    if f.get("ret_1h_pct") is None and num(snap.get("price_change_h1")) is not None:
        f["ret_1h_pct"] = num(snap["price_change_h1"])
        f["ret_1h_source"] = "dexscreener_change"
        missing.pop("ret_1h_pct", None)
    hi = max((p for ts, p, _ in path if t - timedelta(hours=1) <= ts <= t), default=None)
    put("high_1h_usd", hi, "no chart prices in the last hour")
    put("drawdown_from_high_pct", _ret(hi, p_now) if hi else None, "no recent high")
    vol, n_pts = realized_vol_pct(path, t - timedelta(hours=1), t)
    put("vol_15m_pct", vol, f"too few price points ({n_pts}) for volatility")
    f["n_price_points_1h"] = n_pts

    liq_in = [(ts, num(v)) for ts, v in ctx.liq_path]
    liq = sorted(((ts, v) for ts, v in liq_in if ts is not None and ts <= t and v is not None and v >= 0),
                 key=lambda x: x[0])
    dropped_liq = len(liq_in) - len(liq)
    l_now = next((v for ts, v in reversed(liq) if (t - ts).total_seconds() <= 900), None)
    if l_now is None and num(snap.get("liquidity_usd")) is not None:
        l_now = num(snap["liquidity_usd"])
    put("liquidity_usd", l_now, "no liquidity reading")
    l_disc = next((v for ts, v in liq if ctx.discovered_at and ts >= ctx.discovered_at and ts <= t), None)
    put("liq_change_since_discovery_pct", _ret(l_disc, l_now), "no liquidity at discovery")
    l_15 = next((v for ts, v in reversed(liq) if ts <= t - timedelta(minutes=15)), None)
    put("liq_change_15m_pct", _ret(l_15, l_now), "no liquidity 15 minutes earlier")

    # order flow: early-discovery windows (tick resolution) first, then DexScreener counts
    put("trade_rate_per_s", _w(ctx.early, "300", "trade_rate", "per_s"), "no trade stream")
    put("trade_rate_prev_n", _w(ctx.early, "300", "trade_rate", "prev_n"), "no trade stream")
    put("unique_buyers_5m", _w(ctx.early, "300", "buyers", "unique_buyers"), "no trade stream")
    put("buyer_growth_5m", _w(ctx.early, "300", "buyers", "buyer_growth"), "no trade stream")
    put("imbalance_5m", _w(ctx.early, "300", "imbalance", "buy_sell"), "no trade stream")
    put("independent_net_groups_5m", _w(ctx.early, "300", "independent_flow", "net_groups"), "no trade stream")
    put("persistence_5m", _w(ctx.early, "300", "persistence", "positive_share"), "no curve state stream")
    put("volume_accel_5m", _w(ctx.early, "300", "volume", "acceleration"), "no trade stream")
    sp = _w(ctx.early, "300", "sell_pressure", "sell_to_buy")
    b_h1, s_h1 = num(snap.get("buys_h1")), num(snap.get("sells_h1"))
    if sp is None and b_h1 and s_h1 is not None and b_h1 > 0 and s_h1 >= 0:
        sp = round(s_h1 / max(1.0, b_h1), 4)
        f["sell_pressure_source"] = "dexscreener_h1_counts"
    put("sell_pressure", sp, "no buy / sell counts")
    va = f.get("volume_accel_5m")
    v_m5, v_h1 = num(snap.get("volume_m5")), num(snap.get("volume_h1"))
    if va is None and v_m5 is not None and v_m5 >= 0 and v_h1 is not None and v_h1 > 0:
        va = round(v_m5 * 12 / v_h1, 4)
        f["volume_accel_source"] = "dexscreener_m5_vs_h1"
        missing.pop("volume_accel_5m", None)
        f["volume_accel_5m"] = va
    put("median_trade_sol_5m", _w(ctx.early, "300", "trade_sizes", "median_sol"), "no trade stream")

    risk_summary = ((ctx.early or {}).get("risk") or {}).get("summary") or {}
    vol_s = risk_summary.get("volume") or {}
    gross, organic = num(vol_s.get("gross_lamports")), num(vol_s.get("organic_estimate_lamports"))
    put("organic_share", round(min(1.0, max(0.0, organic / gross)), 4) if gross and gross > 0 and organic is not None
        else None,
        "no organic volume estimate (needs the trade stream)")

    acc = (ctx.sm or {}).get("accumulation") or {}
    put("sm_v2_score", (ctx.sm or {}).get("v2_score"), "no Smart Money V2 score")
    put("sm_qualified_buyers", acc.get("qualified_buyers"), "no Smart Money V2 accumulation")
    put("sm_independent_buyers", acc.get("independent_buyers"), "no Smart Money V2 accumulation")
    put("sm_net_flow_usd", acc.get("net_flow_usd"), "no Smart Money V2 accumulation")
    put("sm_selling_pressure", acc.get("selling_pressure"), "no qualified buys or sells")
    put("sm_qualified_sellers", acc.get("qualified_sellers"), "no Smart Money V2 accumulation")
    put("sm_persistence_buckets", acc.get("persistence_buckets"), "no Smart Money V2 accumulation")
    put("early_score", (ctx.early or {}).get("early_score"), "no early-discovery score")
    put("lifecycle", (ctx.early or {}).get("lifecycle"), "no early-discovery lifecycle")
    put("early_risk_score", (ctx.early or {}).get("risk_score"), "no manipulation risk score")
    dep = (ctx.early or {}).get("deployer") or {}
    put("deployer_reputation", dep.get("reputation"), "no deployer history")
    put("deployer_risk", dep.get("risk"), "no deployer record")
    put("deployer_confidence", dep.get("confidence"), "no deployer record")

    put("snapshot_age_s", _age(t, ctx.snapshot_at), "no V1 feature snapshot")
    put("security_age_s", _age(t, ctx.security_at), "no security report")
    put("sm_age_s", _age(t, ctx.sm_at), "no Smart Money V2 score")
    put("early_age_s", _age(t, ctx.early_at), "no early-discovery score")
    put("tick_age_s", _age(t, ctx.last_tick_at), "no ticks")
    f["resolution"] = "tick" if f.get("tick_age_s") is not None and f["tick_age_s"] <= 120 else \
        "snapshot" if f.get("snapshot_age_s") is not None else "none"
    cov = num(ctx.coverage)
    f["coverage"] = None if cov is None else min(1.0, max(0.0, cov))
    f["v1_score"] = num((ctx.snapshot or {}).get("score_total"))
    f["v1_hard_fail"] = (ctx.snapshot or {}).get("score_hard_fail")
    f["dex_id"] = snap.get("dex_id")
    f["curve_status"] = snap.get("curve_status")
    f["missing"] = missing
    f["invalid"] = sorted(set(invalid))
    f["dropped"] = {"price_points": dropped_px, "liquidity_points": dropped_liq,
                    "ticks_unknown_availability": int(ctx.ticks_unknown_availability or 0)}
    return f
