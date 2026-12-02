"""Early momentum features over 5 s, 15 s, 30 s, 1 min, 3 min, 5 min and 15 min windows ending at `as_of`.

Resolution rule: a window is computed from a source only when the source's time resolution is at most a third of
the window (at least three resolvable points) and no recorded coverage gap overlaps it. Otherwise the feature is
returned as {"available": false, "reason": ...}. Minute candles are never interpolated into seconds.

Sources (see TICK_DATA.md):
  swap ticks (PumpPortal trades)      ~1 s (receipt time), wallet and side known
  curve_state ticks (Helius account)  ~1 s (receipt of a processed slot), no wallet; net SOL flow is exact from
                                      the change of the curve's real SOL reserve
  DexScreener points                  30 s;  GeckoTerminal candles 900 s
Holder counts are not in any feed Sirb has open, so holder growth is always unavailable (stated, not guessed).
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Iterable, Sequence

from app.intel.early import FEATURE_VERSION

WINDOWS = (5, 15, 30, 60, 180, 300, 900)
RESOLUTION_S = {"pumpportal": 1.0, "helius_curve": 1.0, "onchain": 0.0, "dexscreener": 30.0, "gecko": 900.0}


@dataclass
class T:
    """A plain tick for feature computation (built from EdTick rows or tests)."""
    ts: datetime
    kind: str                       # swap | curve_state
    provider: str
    price: Decimal | None = None    # SOL per token
    side: int = 0
    wallet: str | None = None
    quote_raw: int | None = None    # lamports
    liq_raw: int | None = None      # curve / pool SOL reserve, lamports
    token_raw: int | None = None    # token base units of a swap


def _na(reason: str) -> dict[str, Any]:
    return {"available": False, "reason": reason}


def _gap_overlaps(gaps: Sequence[tuple[datetime, datetime | None]], a: datetime, b: datetime) -> bool:
    return any(s <= b and (e is None or e >= a) for s, e in gaps)


def _ret(p0: Decimal | None, p1: Decimal | None) -> float | None:
    if not p0 or p1 is None:
        return None
    return float((p1 / p0 - 1) * 100)


def _gini(xs: list[float]) -> float | None:
    xs = sorted(x for x in xs if x > 0)
    n = len(xs)
    if n < 2:
        return None
    cum = sum((i + 1) * x for i, x in enumerate(xs))
    return round((2 * cum) / (n * sum(xs)) - (n + 1) / n, 4)


def _flows(states: list[T]) -> list[tuple[datetime, int]]:
    """Net SOL flow per curve-state change (exact: change of the real SOL reserve)."""
    out = []
    for a, b in zip(states, states[1:]):
        if a.liq_raw is not None and b.liq_raw is not None and b.liq_raw != a.liq_raw:
            out.append((b.ts, b.liq_raw - a.liq_raw))
    return out


def window_features(ticks: Sequence[T], as_of: datetime, w: int, *, gaps=(), member_of: dict | None = None
                    ) -> dict[str, Any]:
    a, prev_a = as_of - timedelta(seconds=w), as_of - timedelta(seconds=2 * w)
    if _gap_overlaps(gaps, prev_a, as_of):
        return {"available": False, "reason": "coverage gap in window"}
    swaps = [t for t in ticks if t.kind == "swap" and t.ts <= as_of and RESOLUTION_S.get(t.provider, 1e9) <= w / 3]
    states = [t for t in ticks if t.kind == "curve_state" and t.ts <= as_of
              and RESOLUTION_S.get(t.provider, 1e9) <= w / 3]
    cur_s = [t for t in swaps if t.ts > a]
    prev_s = [t for t in swaps if prev_a < t.ts <= a]
    st_cur = [t for t in states if t.ts > a]
    out: dict[str, Any] = {"window_s": w}
    # price path: any price source at sufficient resolution
    priced = sorted([t for t in swaps + states if t.price is not None], key=lambda t: t.ts)
    if not priced or RESOLUTION_S.get(priced[-1].provider, 1e9) > w / 3:
        out["price"] = _na(f"no price source with resolution <= {w / 3:.0f}s")
    else:
        def at(t0: datetime) -> Decimal | None:
            ps = [p for p in priced if p.ts <= t0]
            return ps[-1].price if ps else None
        p_now, p_a, p_prev = at(as_of), at(a), at(prev_a)
        r1, r0 = _ret(p_a, p_now), _ret(p_prev, p_a)
        out["price"] = {"available": r1 is not None, "return_pct": r1,
                        "acceleration_pct_points": None if r1 is None or r0 is None else round(r1 - r0, 4),
                        "mcap_growth_pct": r1}        # fixed supply: market-cap growth equals the price return
    if not swaps:
        why = "no trade stream for this token (only streamed tokens have wallets and sides)"
        for k in ("trade_rate", "buyers", "imbalance", "trade_sizes", "concentration", "sell_pressure",
                  "independent_flow"):
            out[k] = _na(why)
    else:
        buys = [t for t in cur_s if t.side > 0]
        sells = [t for t in cur_s if t.side < 0]
        bq = sum(t.quote_raw or 0 for t in buys)
        sq = sum(t.quote_raw or 0 for t in sells)
        pbq = sum(t.quote_raw or 0 for t in prev_s)
        ub, us = {t.wallet for t in buys if t.wallet}, {t.wallet for t in sells if t.wallet}
        pub = {t.wallet for t in prev_s if t.side > 0 and t.wallet}
        out["trade_rate"] = {"available": True, "per_s": round(len(cur_s) / w, 4), "n": len(cur_s),
                             "prev_n": len(prev_s)}
        out["buyers"] = {"available": True, "unique_buyers": len(ub), "unique_sellers": len(us),
                         "buyer_growth": len(ub) - len(pub)}
        out["imbalance"] = {"available": bq + sq > 0,
                            "buy_sell": round((bq - sq) / (bq + sq), 4) if bq + sq else None}
        out["volume"] = {"available": True, "quote_lamports": bq + sq,
                         "acceleration": round((bq + sq) / pbq, 4) if pbq else None}
        sizes = [float(t.quote_raw) / 1e9 for t in buys if t.quote_raw]
        out["trade_sizes"] = {"available": bool(sizes), "median_sol": round(statistics.median(sizes), 6) if sizes
                              else None, "p90_sol": round(sorted(sizes)[int(len(sizes) * 0.9) - 1], 6)
                              if len(sizes) >= 10 else None, "gini": _gini(sizes)}
        by: dict[str, int] = {}
        for t in buys:
            g = (member_of or {}).get(t.wallet, t.wallet) if t.wallet else None
            if g:
                by[g] = by.get(g, 0) + (t.quote_raw or 0)
        top = sorted(by.values(), reverse=True)
        out["concentration"] = {"available": bool(top), "top3_share": round(sum(top[:3]) / sum(top), 4)
                                if top and sum(top) else None, "cluster_adjusted": member_of is not None}
        out["sell_pressure"] = {"available": bq > 0, "sell_to_buy": round(sq / bq, 4) if bq else None}
        groups_b = {(member_of or {}).get(x, x) for x in ub}
        groups_s = {(member_of or {}).get(x, x) for x in us}
        out["independent_flow"] = {"available": True, "net_groups": len(groups_b - groups_s) - len(groups_s - groups_b),
                                   "cluster_adjusted": member_of is not None}
    fl = _flows(states)
    if len(states) < 2:
        out["net_flow"] = _na("no curve / pool state stream")
        out["liquidity"] = _na("no curve / pool state stream")
        out["persistence"] = _na("no curve / pool state stream")
    else:
        cur = [d for t, d in fl if t > a]
        prev = [d for t, d in fl if prev_a < t <= a]
        out["net_flow"] = {"available": True, "net_lamports": sum(cur), "changes": len(cur)}
        liq_now = st_cur[-1].liq_raw if st_cur else None
        before = [t.liq_raw for t in states if t.ts <= a and t.liq_raw is not None]
        out["liquidity"] = {"available": liq_now is not None and bool(before),
                            "change_lamports": (liq_now - before[-1]) if liq_now is not None and before else None,
                            "acceleration": round(sum(cur) / sum(prev), 4) if prev and sum(prev) else None}
        k = 5
        sub = w / k
        pos = sum(1 for i in range(k) if sum(d for t, d in fl
                                             if a + timedelta(seconds=i * sub) < t <= a + timedelta(seconds=(i + 1) * sub)) > 0)
        out["persistence"] = {"available": True, "positive_share": round(pos / k, 2)}
    out["holders"] = _na("holder counts are not in any open feed")
    return out


def momentum(ticks: Iterable[T], as_of: datetime, *, gaps=(), member_of: dict | None = None,
             windows: Sequence[int] = WINDOWS) -> dict[str, Any]:
    ts = sorted(ticks, key=lambda t: t.ts)
    return {"version": FEATURE_VERSION, "as_of": as_of.isoformat(),
            "windows": {str(w): window_features(ts, as_of, w, gaps=gaps, member_of=member_of) for w in windows}}
