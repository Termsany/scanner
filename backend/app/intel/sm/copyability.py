"""Copyability: would a wallet's trades still have been profitable for someone copying them N seconds late?

For each wallet entry at t0 and each delay d in DELAYS, the copier buys at the first price observation at or after
t0 + latency(d) and sells when the wallet sold (+ the same delay) or at the horizon. A delay is only evaluated when
the price data can resolve it: the source's resolution must be <= d, and an observation must exist within
max(1 s, d / 4) after the copy time. Minute candles therefore never answer a 5-second question: those delays are
reported as unavailable, never interpolated. Costs: DEX fee, slippage, price impact from the copy size against the
pool's liquidity, network + priority fees, and a failed-transaction probability (fee lost, no position).
"""

from __future__ import annotations

import bisect
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Sequence

from app.intel.stats import bootstrap_mean_ci

DELAYS = (1, 3, 5, 10, 20, 30, 60, 120, 300)
REFERENCE_DELAYS = (10, 30, 60)      # the copyability score uses the first of these that has enough data
MIN_ENTRIES = 10


@dataclass(frozen=True)
class Tick:
    ts: datetime
    price: float
    liquidity: float | None = None
    resolution_s: float = 0.0        # 0 = an executed trade price; 60 = a 1-minute candle; etc.


@dataclass(frozen=True)
class CopyCosts:
    dex_fee_bps: float = 25.0
    slippage_bps: float = 100.0
    impact_coeff: float = 1.0
    network_fee_usd: float = 0.002
    priority_fee_usd: float = 0.01
    fail_rate: float = 0.03
    min_liquidity_usd: float = 5_000.0
    detection_s: float = 1.0         # time to see the wallet's trade (websocket / poll)
    processing_s: float = 0.3
    provider_s: float = 0.5          # quote / route
    execution_s: float = 1.0         # until the copy lands


@dataclass
class CopyEntry:
    entry_time: datetime
    exit_time: datetime | None
    wallet_return_pct: float | None
    size_usd: float = 100.0
    token: str = ""


@dataclass
class DelayResult:
    delay_s: int
    n: int = 0
    unavailable: int = 0
    no_route: int = 0
    returns: list[float] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        r = self.returns
        return {"delay_s": self.delay_s, "n": self.n, "unavailable": self.unavailable, "no_route": self.no_route,
                "supported": self.n >= MIN_ENTRIES,
                "mean_pct": round(statistics.fmean(r), 4) if r else None,
                "median_pct": round(statistics.median(r), 4) if r else None,
                "mean_ci": bootstrap_mean_ci(r) if len(r) >= 2 else None,
                "win_rate": round(sum(1 for x in r if x > 0) / len(r), 4) if r else None}


def _first_at_or_after(ticks: Sequence[Tick], stamps: list[datetime], t: datetime, window_s: float,
                       need_res: float) -> Tick | None:
    i = bisect.bisect_left(stamps, t)
    end = t + timedelta(seconds=window_s)
    while i < len(ticks) and ticks[i].ts <= end:
        if ticks[i].resolution_s <= need_res:
            return ticks[i]
        i += 1
    return None


def copy_return(e: CopyEntry, ticks: Sequence[Tick], d: int, c: CopyCosts, horizon_s: int = 3600,
                stamps: list[datetime] | None = None) -> tuple[str, float | None]:
    """('ok', net %) | ('unavailable', None) | ('no_route', None)."""
    stamps = stamps or [t.ts for t in ticks]
    win = max(1.0, d / 4)
    t_in = e.entry_time + timedelta(seconds=d)
    a = _first_at_or_after(ticks, stamps, t_in, win, d)
    if a is None:
        return "unavailable", None
    if a.liquidity is not None and a.liquidity < c.min_liquidity_usd:
        return "no_route", None
    t_out = (e.exit_time + timedelta(seconds=d)) if e.exit_time else e.entry_time + timedelta(seconds=horizon_s)
    b = _first_at_or_after(ticks, stamps, t_out, max(win, 60.0 if not e.exit_time else win), max(d, 60))
    if b is None:
        return "unavailable", None
    impact = lambda liq: (c.impact_coeff * e.size_usd / liq * 100.0) if liq else 0.0  # noqa: E731
    one_way = (c.dex_fee_bps + c.slippage_bps) / 100.0
    entry_px = a.price * (1 + (one_way + impact(a.liquidity)) / 100.0)
    exit_px = b.price * (1 - (one_way + impact(b.liquidity)) / 100.0)
    fixed = 2 * (c.network_fee_usd + c.priority_fee_usd) / e.size_usd * 100.0
    gross = (exit_px / entry_px - 1) * 100.0 - fixed
    lost = -(c.network_fee_usd + c.priority_fee_usd) / e.size_usd * 100.0
    return "ok", (1 - c.fail_rate) * gross + c.fail_rate * lost


def copy_curve(entries: Sequence[CopyEntry], ticks_by_token: dict[str, Sequence[Tick]],
               costs: CopyCosts | None = None, delays: Sequence[int] = DELAYS) -> dict[str, Any]:
    c = costs or CopyCosts()
    res = {d: DelayResult(d) for d in delays}
    raw = [e.wallet_return_pct for e in entries if e.wallet_return_pct is not None]
    cache: dict[str, list[datetime]] = {}
    for e in entries:
        ticks = ticks_by_token.get(e.token) or ()
        stamps = cache.setdefault(e.token, [t.ts for t in ticks])
        for d in delays:
            st, r = copy_return(e, ticks, d, c, stamps=stamps)
            if st == "ok":
                res[d].n += 1
                res[d].returns.append(r)
            elif st == "no_route":
                res[d].no_route += 1
            else:
                res[d].unavailable += 1
    curve = [res[d].summary() for d in delays]
    ref = next((x for x in curve if x["delay_s"] in REFERENCE_DELAYS and x["supported"]), None)
    raw_mean = statistics.fmean(raw) if raw else None
    score = None
    if ref is not None:
        # 0.5 = the copy breaks even; scaled by how much of the wallet's own edge survives the delay
        survive = None
        if raw_mean and raw_mean > 0:
            survive = max(0.0, min(1.0, ref["mean_pct"] / raw_mean))
        pos = ref["win_rate"] or 0.0
        breakeven = 1.0 if ref["mean_pct"] > 0 else 0.0
        score = round(0.4 * breakeven + 0.3 * pos + 0.3 * (survive if survive is not None else breakeven), 4)
    total_latency = c.detection_s + c.processing_s + c.provider_s + c.execution_s
    return {"curve": curve, "wallet_raw_mean_pct": round(raw_mean, 4) if raw_mean is not None else None,
            "reference_delay_s": ref["delay_s"] if ref else None,
            "reference_mean_pct": ref["mean_pct"] if ref else None, "copyability": score,
            "latency_budget_s": {"detection": c.detection_s, "processing": c.processing_s,
                                 "provider": c.provider_s, "execution": c.execution_s, "total": total_latency},
            "unsupported_delays": [x["delay_s"] for x in curve if not x["supported"]]}
