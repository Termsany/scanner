"""High-resolution tick storage helpers: load, quality flags, one-minute bars, retention, copyability ticks.

Quality rules (flags; a flagged tick is kept, never silently corrected):
  duplicate        same (provider, slot / tx, side, wallet) as an earlier tick: dropped by the unique key at write
  stale            a curve_state whose slot is lower than one already seen for the token (an older state
                   arriving late): kept for the record, excluded from price paths
  abnormal_price   a price more than ABNORMAL_X times away from the token's rolling median of the previous 20
                   ticks (a failed parse, a dust trade at a wild price, a multi-hop leg): excluded from features
  multi_hop        PumpPortal trades are single-pool by construction; a swap whose SOL leg is zero is flagged
  usd_unavailable  no SOL/USD point within tolerance: price_usd stays NULL (never guessed)
Retention: raw ticks INTEL_TICK_RETENTION_HOURS (48 h by default), then one-minute OHLC bars per provider are kept
INTEL_TICK_BAR_RETENTION_DAYS (30 days). Bars are built before ticks are deleted.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Iterable, Sequence

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.intel.early.momentum import RESOLUTION_S, T
from app.intel.features import utc

ABNORMAL_X = 20.0


def quality_flags(ticks: Sequence[T], slots: Sequence[int | None] | None = None) -> list[set[str]]:
    """Flags per tick (same order). Ticks must be one token's, sorted by time."""
    out: list[set[str]] = []
    window: list[float] = []
    max_slot: int | None = None
    for i, t in enumerate(ticks):
        f: set[str] = set()
        s = slots[i] if slots is not None else None
        if t.kind == "curve_state" and s is not None:
            if max_slot is not None and s < max_slot:
                f.add("stale")
            max_slot = s if max_slot is None else max(max_slot, s)
        if t.kind == "swap" and (t.quote_raw == 0):
            f.add("multi_hop")
        if t.price is not None and t.price > 0:
            p = float(t.price)
            if len(window) >= 5:
                med = statistics.median(window)
                if med > 0 and (p > med * ABNORMAL_X or p < med / ABNORMAL_X):
                    f.add("abnormal_price")
            if "abnormal_price" not in f and "stale" not in f:
                window.append(p)
                if len(window) > 20:
                    window.pop(0)
        out.append(f)
    return out


def clean(ticks: Sequence[T], slots: Sequence[int | None] | None = None) -> list[T]:
    """Ticks usable for features: stale, abnormal and multi-hop ticks removed."""
    fl = quality_flags(ticks, slots)
    return [t for t, f in zip(ticks, fl) if not f]


async def load(session: AsyncSession, chain: str, tokens: list[str], start: datetime, end: datetime,
               until_available: datetime | None = None) -> dict[str, list[T]]:
    """Ticks per token in [start, end], cleaned, as momentum.T. `until_available` keeps it point in time (a tick
    is usable once received: ts is the receipt time for every current source)."""
    from app.intel.early.models import EdTick as K

    out: dict[str, list[T]] = defaultdict(list)
    hi = min(end, until_available) if until_available else end
    for i in range(0, len(tokens), 200):
        part = tokens[i:i + 200]
        rows = (await session.execute(select(K.token_address, K.ts, K.kind, K.provider, K.price_native, K.side,
                                             K.wallet, K.quote_raw, K.liquidity_native_raw, K.slot, K.token_raw).where(
            K.chain == chain, K.token_address.in_(part), K.ts >= start, K.ts <= hi).order_by(K.ts, K.id))).all()
        raw: dict[str, list[tuple[T, int | None]]] = defaultdict(list)
        for tok, ts, kind, prov, px, side, w, q, liq, slot, tr in rows:
            raw[tok].append((T(utc(ts), kind, prov, Decimal(px) if px is not None else None, int(side or 0), w,
                               int(q) if q is not None else None, int(liq) if liq is not None else None,
                               int(tr) if tr is not None else None), slot))
        for tok, lst in raw.items():
            out[tok] = clean([x for x, _ in lst], [s for _, s in lst])
    return out


async def copy_ticks(session: AsyncSession, chain: str, tokens: list[str], start: datetime, end: datetime
                     ) -> dict[str, list[Any]]:
    """Ticks in the Smart Money copyability format (USD price, resolution in seconds). Tick timestamps are
    receipt times (~1 s), so they resolve copy delays of 1 s and more; only ticks with a USD price are used."""
    from app.intel.early.models import EdTick as K
    from app.intel.sm.copyability import Tick

    out: dict[str, list[Any]] = defaultdict(list)
    for i in range(0, len(tokens), 200):
        part = tokens[i:i + 200]
        rows = (await session.execute(select(K.token_address, K.ts, K.price_usd, K.provider, K.flags,
                                             K.liquidity_native_raw).where(
            K.chain == chain, K.token_address.in_(part), K.ts >= start, K.ts <= end,
            K.price_usd.is_not(None)).order_by(K.ts))).all()
        for tok, ts, px, prov, flags, _liq in rows:
            if flags and ({"abnormal_price", "stale"} & set(flags)):
                continue
            out[tok].append(Tick(utc(ts), float(px), None, float(RESOLUTION_S.get(prov, 1.0))))
    return out


def bars(ticks: Iterable[tuple[str, str, datetime, str, Any, int, str | None, Any]]) -> list[dict[str, Any]]:
    """(chain, token, ts, provider, price_native, side, wallet, quote_raw) -> one-minute OHLC bar rows."""
    g: dict[tuple, dict[str, Any]] = {}
    for chain, tok, ts, prov, px, side, w, q in sorted(ticks, key=lambda x: x[2]):
        m = utc(ts).replace(second=0, microsecond=0)
        k = (chain, tok, m, prov)
        b = g.get(k)
        if b is None:
            b = g[k] = {"chain": chain, "token_address": tok, "minute": m, "provider": prov, "open_native": None,
                        "high_native": None, "low_native": None, "close_native": None, "n_ticks": 0, "n_swaps": 0,
                        "buy_quote_raw": Decimal(0), "sell_quote_raw": Decimal(0), "_w": set()}
        b["n_ticks"] += 1
        if px is not None:
            p = Decimal(px)
            b["open_native"] = b["open_native"] if b["open_native"] is not None else p
            b["high_native"] = p if b["high_native"] is None else max(b["high_native"], p)
            b["low_native"] = p if b["low_native"] is None else min(b["low_native"], p)
            b["close_native"] = p
        if side:
            b["n_swaps"] += 1
            if q is not None:
                b["buy_quote_raw" if side > 0 else "sell_quote_raw"] += Decimal(q)
        if w:
            b["_w"].add(w)
    out = []
    for b in g.values():
        b["unique_wallets"] = len(b.pop("_w"))
        out.append(b)
    return out


async def downsample_and_expire(session: AsyncSession, settings: Any, now: datetime, limit: int = 20_000
                                ) -> dict[str, int]:
    """Bars for ticks older than the raw retention, then delete those ticks; expire old bars. Bounded per call."""
    from app.intel.early.models import EdTick as K, EdTickBar
    from app.intel.store import insert_ignore

    cutoff = now - timedelta(hours=float(settings.intel_tick_retention_hours))
    # whole minutes only, so a bar is never built from half a minute
    cutoff = cutoff.replace(second=0, microsecond=0)
    rows = (await session.execute(select(K.id, K.chain, K.token_address, K.ts, K.provider, K.price_native, K.side,
                                         K.wallet, K.quote_raw, K.flags).where(K.ts < cutoff)
                                  .order_by(K.ts).limit(limit))).all()
    if not rows:
        n_bars = 0
    else:
        last_min = utc(rows[-1][3]).replace(second=0, microsecond=0)
        if len(rows) == limit:      # the last minute may continue past the limit: leave it for the next call
            rows = [r for r in rows if utc(r[3]) < last_min] or rows
        usable = [(c, t, ts, p, px, sd, w, q) for _id, c, t, ts, p, px, sd, w, q, fl in rows
                  if not (fl and ({"abnormal_price", "stale"} & set(fl)))]
        n_bars = await insert_ignore(session, EdTickBar, bars(usable), ["chain", "token_address", "minute",
                                                                         "provider"])
        ids = [r[0] for r in rows]
        for i in range(0, len(ids), 1000):
            await session.execute(delete(K).where(K.id.in_(ids[i:i + 1000])))
    bar_cut = now - timedelta(days=float(settings.intel_tick_bar_retention_days))
    old = (await session.execute(select(func.count()).select_from(EdTickBar).where(EdTickBar.minute < bar_cut))).scalar()
    if old:
        await session.execute(delete(EdTickBar).where(EdTickBar.minute < bar_cut))
    return {"ticks_expired": len(rows), "bars": n_bars, "bars_expired": int(old or 0)}


async def coverage(session: AsyncSession, since: datetime) -> dict[str, Any]:
    """Tick coverage for the dashboard: ticks, tokens and USD coverage per provider and kind."""
    from app.intel.early.models import EdTick as K

    rows = (await session.execute(select(K.provider, K.kind, func.count(), func.count(func.distinct(K.token_address)),
                                         func.count(K.price_usd), func.min(K.ts), func.max(K.ts)).where(
        K.ts >= since).group_by(K.provider, K.kind))).all()
    return {"since": since.isoformat(), "by_source": [
        {"provider": p, "kind": k, "ticks": n, "tokens": nt, "usd_share": round(nu / n, 4) if n else None,
         "first": utc(a).isoformat() if a else None, "last": utc(b).isoformat() if b else None,
         "resolution_s": RESOLUTION_S.get(p)} for p, k, n, nt, nu, a, b in rows]}
