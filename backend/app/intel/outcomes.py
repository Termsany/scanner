"""Signal outcomes at fixed horizons (pure maths) and the tracker that prices tracked events.

End states: COMPLETED (every horizon measured), EXPIRED (window over, some horizons without data: partial results
kept and labelled), DATA_UNAVAILABLE (no horizon could be measured).

Rules (tests/test_intel_outcomes.py)
  * A horizon is only scored once it has passed; until then no row exists for it.
  * Price at a horizon = the last observation at or before it, no older than the tolerance. None -> the horizon is
    DATA_UNAVAILABLE. Missing data is never a success: hit flags stay 'unknown', returns stay None.
  * A token whose pair disappears from the provider (two or more consecutive 'not present' observations and never
    back) is DEAD: return -100 %, rug = True, sellable = False. Dead tokens are never dropped.
  * Target-before-stop: scanned in time order. Both crossed inside one candle, or first crossing observed only
    after a gap longer than GAP_LIMIT_S -> 'ambiguous' (the order is not known).
  * Only observations after the entry count (a candle that opened before the entry is excluded).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Iterable

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.intel import OUTCOME_VERSION
from app.intel.features import utc
from app.intel.lifecycle import transition
from app.intel.models import IntelSignalOutcome, PriceObservation, SignalEvent, State
from app.intel.store import dq, heartbeat, insert_ignore

log = logging.getLogger("intel.outcomes")

HORIZONS: tuple[tuple[str, int], ...] = (
    ("1m", 60), ("5m", 300), ("15m", 900), ("30m", 1800), ("1h", 3600), ("6h", 6 * 3600), ("24h", 24 * 3600),
    ("72h", 72 * 3600), ("7d", 7 * 24 * 3600),
)
TARGETS = (10, 20, 30, 50, 100)
STOPS = (5, 10, 15, 20)
GAP_LIMIT_S = 300
RUG_LIQ_DROP_PCT = 80.0
RUG_PRICE_DROP_PCT = 90.0
MIN_SELLABLE_LIQ_USD = 1_000.0
DEFAULT_ROUNDTRIP_COST_PCT = 2.5
# how often a tracked token is priced, by the age of its youngest open event (storage: see DATA_DICTIONARY.md).
# Each step stays inside the tolerance of the horizons it serves (tolerance_s).
CADENCE = ((3600, 0), (24 * 3600, 300), (10**9, 1800))     # (age below, seconds between prices)


def cadence_s(age_s: float) -> int:
    return next(c for limit, c in CADENCE if age_s < limit)     # 2 x (0.25 % DEX fee + ~1 % slippage) for a small research-sized order


def tolerance_s(h: int) -> int:
    """How old the last observation may be and still stand for the price at horizon h."""
    return int(max(30, min(0.25 * h, 3600)))


@dataclass(frozen=True)
class Point:
    ts: datetime
    price: float | None
    high: float | None = None
    low: float | None = None
    liquidity: float | None = None
    present: bool = True
    interval_s: int = 0

    @property
    def end(self) -> datetime:
        return self.ts + timedelta(seconds=self.interval_s)


def _pct(p: float | None, entry: float) -> float | None:
    return None if p is None else round((p / entry - 1.0) * 100.0, 4)


def _dead_since(points: list[Point]) -> datetime | None:
    """Time the pair vanished for good (>= 2 consecutive 'not present' to the end), else None."""
    tail = 0
    for p in reversed(points):
        if p.present:
            break
        tail += 1
    if tail >= 2:
        return points[len(points) - tail].ts
    return None


def first_hits(entry: float, t0: datetime, pts: list[Point], targets: Iterable[int] = TARGETS,
               stops: Iterable[int] = STOPS, complete: bool = True) -> tuple[dict, dict, dict]:
    """For every (target, stop) pair: 'target' | 'stop' | 'ambiguous' | 'neither' | 'unknown'.

    A crossing is 'uncertain' when it is first seen right after a gap longer than GAP_LIMIT_S (the other level may
    have been crossed unseen inside the gap). Both levels crossed in the same observation / candle -> ambiguous.
    `complete` = the window is fully observed; otherwise nothing-hit is 'unknown', not 'neither'."""
    first_t: dict[int, tuple[datetime, bool]] = {}
    first_s: dict[int, tuple[datetime, bool]] = {}
    prev = t0
    for p in pts:
        hi = p.high if p.high is not None else p.price
        lo = p.low if p.low is not None else p.price
        gap = (p.ts - prev).total_seconds() > GAP_LIMIT_S
        prev = p.end
        if hi is None or lo is None:
            continue
        at = p.end
        for t in targets:
            if t not in first_t and hi >= entry * (1 + t / 100):
                first_t[t] = (at, gap)
        for s in stops:
            if s not in first_s and lo <= entry * (1 - s / 100):
                first_s[s] = (at, gap)
    hits: dict[str, str] = {}
    for t in targets:
        for s in stops:
            a, b = first_t.get(t), first_s.get(s)
            k = f"t{t}_s{s}"
            if a is None and b is None:
                hits[k] = "neither" if complete else "unknown"
            elif b is None:
                hits[k] = "ambiguous" if a[1] else "target"
            elif a is None:
                hits[k] = "ambiguous" if b[1] else "stop"
            elif a[0] == b[0]:
                hits[k] = "ambiguous"
            else:
                first, label = (a, "target") if a[0] < b[0] else (b, "stop")
                hits[k] = "ambiguous" if first[1] else label
    tt = {str(t): int((v[0] - t0).total_seconds()) for t, v in first_t.items()}
    ts = {str(s): int((v[0] - t0).total_seconds()) for s, v in first_s.items()}
    return hits, tt, ts


def compute_horizon(entry: float, entry_liq: float | None, t0: datetime, points: list[Point], h: int, *,
                    cost_pct: float = DEFAULT_ROUNDTRIP_COST_PCT, unsellable_at_entry: bool = False) -> dict[str, Any]:
    """One horizon's outcome (the horizon must already have passed)."""
    end = t0 + timedelta(seconds=h)
    win = [p for p in points if p.ts >= t0 and p.end <= end and (p.ts > t0 or p.interval_s > 0)]
    dead_at = _dead_since([p for p in points if p.ts >= t0])
    priced = [p for p in win if p.present and p.price is not None]
    out: dict[str, Any] = {"n_points": len(win), "status": "DATA_UNAVAILABLE", "price_usd": None,
                           "gross_return_pct": None, "net_return_pct": None, "mfe_pct": None, "mae_pct": None,
                           "max_drawdown_pct": None, "time_to_peak_s": None, "liquidity_change_pct": None,
                           "sellable": None, "rug": None, "first_hit": None, "time_to_target_s": None,
                           "time_to_stop_s": None, "max_gap_s": None, "source": None}
    if win:
        stamps = [t0] + [p.ts for p in win]
        out["max_gap_s"] = int(max((b - a).total_seconds() for a, b in zip(stamps, stamps[1:])))
        out["source"] = "candles" if any(p.interval_s for p in win) else "points"

    at_h = [p for p in priced if (end - (p.end if p.interval_s else p.ts)).total_seconds() <= tolerance_s(h)]
    dead = dead_at is not None and dead_at <= end
    if priced:
        highs = [(p.high if p.high is not None else p.price, p) for p in priced]
        lows = [p.low if p.low is not None else p.price for p in priced]
        peak, peak_p = max(highs, key=lambda x: x[0])
        out["mfe_pct"] = _pct(max(peak, entry), entry) if peak is not None else None
        out["mae_pct"] = _pct(min(min(lows), entry), entry)
        out["time_to_peak_s"] = int(((peak_p.end if peak_p.interval_s else peak_p.ts) - t0).total_seconds())
        run_peak, dd = entry, 0.0
        for p in priced:
            hi = p.high if p.high is not None else p.price
            lo = p.low if p.low is not None else p.price
            run_peak = max(run_peak, hi)
            dd = max(dd, (1 - lo / run_peak) * 100.0)
        out["max_drawdown_pct"] = round(dd, 4)
        complete = bool(at_h) or dead
        hits, tt, ts = first_hits(entry, t0, priced, complete=complete)
        out.update(first_hit=hits, time_to_target_s=tt, time_to_stop_s=ts)

    liq_now = next((p.liquidity for p in reversed(priced) if p.liquidity is not None), None)
    if entry_liq and liq_now is not None:
        out["liquidity_change_pct"] = round((liq_now / entry_liq - 1) * 100.0, 4)

    if dead:
        out.update(status="COMPLETE", price_usd=0.0, gross_return_pct=-100.0, net_return_pct=-100.0, rug=True,
                   sellable=False, mae_pct=-100.0, liquidity_change_pct=-100.0, source="vanished")
        out["max_drawdown_pct"] = 100.0
        return out
    if not at_h:
        return out          # DATA_UNAVAILABLE: no price near the horizon; nothing counts as a win
    px = at_h[-1].price
    gross = _pct(px, entry)
    out.update(status="COMPLETE", price_usd=px, gross_return_pct=gross,
               net_return_pct=None if gross is None else round(gross - cost_pct, 4))
    liq_drop = out["liquidity_change_pct"] is not None and out["liquidity_change_pct"] <= -RUG_LIQ_DROP_PCT
    px_drop = out["mae_pct"] is not None and out["mae_pct"] <= -RUG_PRICE_DROP_PCT
    out["rug"] = bool(liq_drop or px_drop)
    if unsellable_at_entry or out["rug"]:
        out["sellable"] = False
    elif liq_now is None:
        out["sellable"] = None
    else:
        out["sellable"] = liq_now >= MIN_SELLABLE_LIQ_USD
    return out


def due_horizons(t0: datetime, now: datetime, done: set[str]) -> list[tuple[str, int]]:
    return [(n, h) for n, h in HORIZONS if n not in done and now >= t0 + timedelta(seconds=h + tolerance_s(h))]


def _f(v: Decimal | float | None) -> float | None:
    return None if v is None else float(v)


async def load_path(session: AsyncSession, chain: str, token: str, start: datetime, end: datetime) -> list[Point]:
    rows = (await session.execute(
        select(PriceObservation).where(PriceObservation.chain == chain, PriceObservation.token_address == token,
                                       PriceObservation.ts >= start - timedelta(hours=1),
                                       PriceObservation.ts <= end).order_by(PriceObservation.ts)
    )).scalars().all()
    return [Point(ts=utc(r.ts), price=_f(r.price_usd), high=_f(r.high_usd), low=_f(r.low_usd),
                  liquidity=_f(r.liquidity_usd), present=r.present, interval_s=r.interval_s) for r in rows]


def _unsellable_flags(features: dict[str, Any] | None) -> bool:
    f = features or {}
    return bool(f.get("is_honeypot") or f.get("cannot_sell_all") or (f.get("sell_tax") or 0) >= 50)


async def evaluate_event(session: AsyncSession, ev: SignalEvent, now: datetime,
                         features: dict[str, Any] | None = None) -> int:
    """Score every due horizon of one event; move the event on when all are final. Returns rows written."""
    t0 = utc(ev.signal_time)
    done_rows = (await session.execute(select(IntelSignalOutcome.horizon, IntelSignalOutcome.status)
                                       .where(IntelSignalOutcome.signal_event_id == ev.id))).all()
    final = {h for h, s in done_rows if s == "COMPLETE"}
    todo = due_horizons(t0, now, final)
    entry = _f(ev.entry_price_usd)
    if not todo and len(final) < len(HORIZONS) and now <= utc(ev.track_until or now):
        return 0
    written = 0
    if entry and entry > 0 and todo:
        pts = await load_path(session, ev.chain, ev.token_address, t0, now)
        rows = []
        for name, h in todo:
            o = compute_horizon(entry, _f(ev.entry_liquidity_usd), t0, pts, h,
                                unsellable_at_entry=_unsellable_flags(features))
            rows.append({"signal_event_id": ev.id, "horizon": name, "horizon_seconds": h,
                         "outcome_version": OUTCOME_VERSION, "computed_at": now,
                         **{k: (Decimal(str(v)) if k == "price_usd" and v is not None else v) for k, v in o.items()}})
        # a DATA_UNAVAILABLE row may be replaced later (a backfill may bring candles); COMPLETE rows are final
        await session.execute(delete(IntelSignalOutcome).where(
            IntelSignalOutcome.signal_event_id == ev.id, IntelSignalOutcome.status != "COMPLETE",
            IntelSignalOutcome.horizon.in_([r["horizon"] for r in rows])))
        written = await insert_ignore(session, IntelSignalOutcome, rows, ["signal_event_id", "horizon"])
        final |= {r["horizon"] for r in rows if r["status"] == "COMPLETE"}
        if pts:
            ev.last_priced_at = pts[-1].ts
    elif todo:   # no usable entry price: every due horizon is unavailable
        rows = [{"signal_event_id": ev.id, "horizon": n, "horizon_seconds": h, "status": "DATA_UNAVAILABLE",
                 "outcome_version": OUTCOME_VERSION, "computed_at": now, "n_points": 0} for n, h in todo]
        written = await insert_ignore(session, IntelSignalOutcome, rows, ["signal_event_id", "horizon"])

    all_rows = dict((await session.execute(select(IntelSignalOutcome.horizon, IntelSignalOutcome.status)
                                            .where(IntelSignalOutcome.signal_event_id == ev.id))).all())
    if ev.state == State.TRACKING:
        if len(all_rows) == len(HORIZONS):
            n_ok = sum(1 for s in all_rows.values() if s == "COMPLETE")
            if n_ok == len(HORIZONS):
                transition(ev, State.COMPLETED, now)
            elif n_ok == 0:
                transition(ev, State.DATA_UNAVAILABLE, now, "no price at any horizon")
            else:   # the window is over with gaps: partial results, kept and labelled
                transition(ev, State.EXPIRED, now, f"{len(HORIZONS) - n_ok} horizons without data")
        elif ev.track_until is not None and now > utc(ev.track_until):
            missing = [(n, h) for n, h in HORIZONS if n not in all_rows]
            await insert_ignore(session, IntelSignalOutcome, [
                {"signal_event_id": ev.id, "horizon": n, "horizon_seconds": h, "status": "EXPIRED",
                 "outcome_version": OUTCOME_VERSION, "computed_at": now, "n_points": 0} for n, h in missing],
                ["signal_event_id", "horizon"])
            transition(ev, State.EXPIRED, now, f"{len(missing)} horizons never scored")
    return written


class OutcomeTracker:
    """INTEL_OUTCOMES_ENABLED: price tracked tokens (DexScreener, own budget) and score due horizons."""

    def __init__(self, settings: Any, session_factory: Any, price_fetch: Any) -> None:
        """price_fetch(chain, [addresses]) -> {address: {"price": float|None, "liquidity": float|None}}; an
        address missing from the answer is recorded as not present."""
        from app.intel.ratelimit import RequestBudget

        self.settings = settings
        self.session_factory = session_factory
        self.price_fetch = price_fetch
        self.budget = RequestBudget(per_minute=settings.intel_outcome_requests_per_minute)
        # single-VPS research stack: the static DexScreener allocation and a circuit breaker (provider_budget.py);
        # None elsewhere (the budget above is then the only bound, as before)
        self.governor: Any = None

    async def _fetch(self, chain: str, addrs: list[str]) -> dict[str, Any]:
        """One budgeted price request. Raises on any refusal or error (the caller records it as a gap)."""
        if self.governor is not None:
            self.governor.acquire()             # never waits: refused -> BreakerOpen / QuotaRefused
        await self.budget.take()
        try:
            got = await self.price_fetch(chain, addrs)
        except Exception as e:
            if self.governor is not None:
                self.governor.breaker.failure(rate_limited="429" in repr(e) or "RateLimited" in type(e).__name__)
            raise
        if self.governor is not None:
            self.governor.breaker.success()
        return got

    async def run_once(self, now: datetime | None = None) -> dict[str, int]:
        """Three phases, each in short transactions: read what to price; fetch prices with no transaction open
        (network time never holds locks or a connection) and write each batch; evaluate events in batches."""
        from app.intel.models import FeatureSnapshot
        from app.intel.pace import Pacer
        from app.intel.store import intel_slot

        now = now or datetime.now(timezone.utc)
        pacer = Pacer.from_settings(self.settings)
        per = max(1, int(getattr(self.settings, "intel_batch_rows", 250)))
        stats = {"priced": 0, "absent": 0, "events": 0, "rows": 0, "errors": 0}
        async with intel_slot(self.settings), self.session_factory() as session:
            tracking = (await session.execute(
                select(SignalEvent.id, SignalEvent.chain, SignalEvent.token_address, SignalEvent.signal_time,
                       SignalEvent.track_until).where(SignalEvent.state == State.TRACKING)
                .order_by(SignalEvent.signal_time).limit(20_000))).all()
            youngest: dict[tuple[str, str], float] = {}
            for _, c, a, st, tu in tracking:
                if now <= utc(tu or now):
                    age = (now - utc(st)).total_seconds()
                    youngest[(c, a)] = min(age, youngest.get((c, a), age))
            last_px: dict[tuple[str, str], datetime] = {}
            keys = list(youngest)
            for i in range(0, len(keys), 500):
                part = [a for _, a in keys[i:i + 500]]
                for c, a, ts in (await session.execute(
                        select(PriceObservation.chain, PriceObservation.token_address, func.max(PriceObservation.ts))
                        .where(PriceObservation.source == "dexscreener", PriceObservation.token_address.in_(part))
                        .group_by(PriceObservation.chain, PriceObservation.token_address))).all():
                    last_px[(c, a)] = utc(ts)
        tokens: dict[str, list[str]] = {}
        for (c, a), age in sorted(youngest.items(), key=lambda kv: kv[1]):     # youngest (tightest) first
            lp = last_px.get((c, a))
            if lp is None or (now - lp).total_seconds() + 1 >= cadence_s(age):
                tokens.setdefault(c, []).append(a)
        stats["skipped_cadence"] = len(youngest) - sum(len(v) for v in tokens.values())
        n = 0
        for chain, addrs in tokens.items():
            addrs = addrs[: max(0, self.settings.intel_outcome_max_tokens - n)]
            n += len(addrs)
            for i in range(0, len(addrs), 30):
                batch = addrs[i:i + 30]
                err = None
                unconfirmed: list[str] = []
                try:
                    got = await self._fetch(chain, batch)           # no transaction is open here
                except Exception as e:
                    stats["errors"] += 1
                    got, err = None, e
                if got is not None:
                    # A batch answer can leave a live token out. "Not present" is only recorded when a second,
                    # single-purpose ask confirms it; if that ask is refused or fails, nothing is recorded for those
                    # tokens (a gap, never a vanished market: missing data is not a negative outcome).
                    missing = [a for a in batch if (got.get(a) or {}).get("price") is None]
                    if missing:
                        try:
                            again = await self._fetch(chain, missing)
                            got = {**got, **{a: v for a, v in again.items() if v}}
                        except Exception:
                            unconfirmed = [a for a in missing if (got.get(a) or {}).get("price") is None]
                async with intel_slot(self.settings), self.session_factory() as session:
                    if got is None:
                        dq(session, "provider_error", provider="dexscreener", chain=chain,
                           detail={"error": repr(err)[:200], "tokens_unpriced": len(batch)})
                    else:
                        rows = []
                        if unconfirmed:
                            stats["unconfirmed"] = stats.get("unconfirmed", 0) + len(unconfirmed)
                            dq(session, "outcome_unconfirmed_absent", provider="dexscreener", chain=chain,
                               count=len(unconfirmed), detail={"tokens": unconfirmed[:30],
                                                               "note": "absence not confirmed; no row written"})
                        for a in batch:
                            if a in unconfirmed:
                                continue
                            g = got.get(a)
                            present = g is not None and g.get("price") is not None
                            stats["priced" if present else "absent"] += 1
                            rows.append({"chain": chain, "token_address": a, "ts": now, "interval_s": 0,
                                         "price_usd": Decimal(str(g["price"])) if present else None,
                                         "liquidity_usd": Decimal(str(g["liquidity"])) if present and
                                         g.get("liquidity") is not None else None, "present": present,
                                         "source": "dexscreener"})
                        await insert_ignore(session, PriceObservation, rows,
                                            ["chain", "token_address", "ts", "source"])
                    await session.commit()
                await pacer.tick()
        ids = [r[0] for r in tracking]
        for i in range(0, len(ids), per):
            async with intel_slot(self.settings), self.session_factory() as session:
                events = (await session.execute(select(SignalEvent).where(SignalEvent.id.in_(ids[i:i + per]))
                                                .order_by(SignalEvent.signal_time))).scalars().all()
                snap_ids = [ev.feature_snapshot_id for ev in events if ev.feature_snapshot_id]
                feats = dict((await session.execute(
                    select(FeatureSnapshot.id, FeatureSnapshot.features)
                    .where(FeatureSnapshot.id.in_(snap_ids or [-1])))).all())
                for ev in events:
                    stats["rows"] += await evaluate_event(session, ev, now, feats.get(ev.feature_snapshot_id))
                    stats["events"] += 1
                    await pacer.tick()
                await session.commit()
            await pacer.pause()
        async with intel_slot(self.settings), self.session_factory() as session:
            await heartbeat(session, "worker:outcomes", **stats)
            await session.commit()
        return stats

    async def run_forever(self) -> None:
        if not self.settings.intel_outcomes_enabled:
            log.info("intel outcomes off (INTEL_OUTCOMES_ENABLED=false)")
            return
        from app.intel.retention import apply_retention

        last_daily = None
        while True:
            try:
                await self.run_once()
                today = datetime.now(timezone.utc).date()
                if last_daily != today:
                    from app.intel.wallets import snapshot_wallets

                    async with self.session_factory() as session:
                        await snapshot_wallets(session)
                        await apply_retention(session, self.settings)
                        await session.commit()
                    last_daily = today
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("intel outcome pass failed")
            await asyncio.sleep(self.settings.intel_outcome_interval_seconds)


def dexscreener_fetch(dex: Any):
    """Adapter over the scanner's DexScreenerClient (one /tokens call per 30 addresses)."""
    from app.models import Chain
    from app.scanner_worker import select_primary_pair

    async def fetch(chain: str, addrs: list[str]) -> dict[str, dict[str, float | None]]:
        c = Chain(chain)
        pairs = await dex.pairs_for_tokens(c, addrs)
        out: dict[str, dict[str, float | None]] = {}
        for a in addrs:
            p = select_primary_pair(c, a, pairs)
            if p is None:
                continue
            try:
                price = float(p.get("priceUsd")) if p.get("priceUsd") is not None else None
            except (TypeError, ValueError):
                price = None
            liq = (p.get("liquidity") or {}).get("usd")
            out[a] = {"price": price, "liquidity": float(liq) if liq is not None else None}
        return out

    return fetch
