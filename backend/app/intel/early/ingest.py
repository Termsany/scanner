"""Research ingestion of discovery events and ticks.

Two kinds of input:
  * the in-memory tap (app.discovery_tap) filled by the curve / graduation feeds: drained in bounded batches;
  * stored research rows, read through persistent checkpoints (cursor per source in intel_job_checkpoints):
    feature snapshots (DexScreener pool creation as the scanner saw it), V1 tracker trades (wallet entries and
    exits), price observations (inferred liquidity removals).

Correctness rules:
  * idempotent: every event / tick has a deterministic key; unique constraints + ON CONFLICT DO NOTHING; an
    in-memory recent-key set only saves round trips;
  * out of order is fine: rows keep their own event_time / detected_at; nothing assumes arrival order;
  * finality: events from "processed" feeds stay marked processed; a later confirmed source for the same
    transaction upgrades them;
  * coverage gaps are rows, never silence: stream disconnects (from the tap's marks), tap overflow (items the
    bounded queue dropped), process restarts (the tap is in memory) and tick budget overflow all open a gap;
  * bounded: at most INTEL_DISCOVERY_DRAIN_MAX items per pass, at most INTEL_TICK_MAX_PER_MINUTE ticks stored per
    minute (the rest counted as a gap), short transactions.
"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.intel.early import normalize as N
from app.intel.features import utc

log = logging.getLogger("intel.early")

TAP_SOURCES = ("pumpportal", "helius_curve", "pumpportal_migration", "helius_migration_tx")


class RecentKeys:
    def __init__(self, cap: int = 200_000) -> None:
        self.cap = cap
        self.d: OrderedDict[str, None] = OrderedDict()

    def seen(self, k: str) -> bool:
        if k in self.d:
            self.d.move_to_end(k)
            return True
        self.d[k] = None
        if len(self.d) > self.cap:
            self.d.popitem(last=False)
        return False


class Ingestor:
    def __init__(self, settings: Any, tap: Any = None, clock: Any = None) -> None:
        self.s = settings
        self.tap = tap
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.recent = RecentKeys()
        self.last_progress: dict[str, float] = {}
        self.dropped_seen: dict[str, int] = {}
        self.tick_minute: tuple[datetime, int] | None = None
        self.tick_over: dict[datetime, int] = {}
        self.stats: dict[str, int] = {"items": 0, "events": 0, "ticks": 0, "duplicates": 0, "gaps": 0,
                                      "ticks_over_budget": 0}
        self.started = False

    # ---- tap -------------------------------------------------------------------------------------------------
    def normalize(self, items: list[dict[str, Any]]) -> tuple[list[N.Ev], list[N.Tk]]:
        evs: list[N.Ev] = []
        tks: list[N.Tk] = []
        for it in items:
            src, kind = it.get("source"), it.get("kind")
            try:
                if src in ("pumpportal", "pumpportal_migration"):
                    e, t = N.from_pumpportal(it)
                    if kind in ("buy", "sell") and e:
                        first = N.Ev("FIRST_TRADE", e[0].chain, e[0].token, e[0].provider, e[0].detected_at,
                                     tx=e[0].tx, wallet=e[0].wallet, confidence=0.7,
                                     data={"side": kind, "flags": ["time_is_receipt", "first_seen_by_feed"]},
                                     dedupe="first_trade")
                        e = e + [first]
                elif src == "helius_curve":
                    e, t = N.from_curve_account(it, self.last_progress)
                elif src == "helius_migration_tx":
                    e, t = N.from_migration_tx(it)
                else:
                    continue
            except Exception:                    # one malformed message never stops the batch
                log.debug("intel early: cannot normalize %s/%s", src, kind, exc_info=True)
                continue
            evs += e
            tks += t
        return evs, tks

    def _tick_budget(self, ticks: list[N.Tk]) -> list[N.Tk]:
        cap = int(self.s.intel_tick_max_per_minute)
        out = []
        for t in ticks:
            m = t.ts.replace(second=0, microsecond=0)
            if self.tick_minute is None or self.tick_minute[0] != m:
                self.tick_minute = (m, 0)
            if self.tick_minute[1] >= cap:
                self.tick_over[m] = self.tick_over.get(m, 0) + 1
                self.stats["ticks_over_budget"] += 1
                continue
            self.tick_minute = (m, self.tick_minute[1] + 1)
            out.append(t)
        return out

    async def _sol_usd(self, session: AsyncSession, times: list[datetime]) -> Any:
        from app.intel.sm.sync import price_at, sol_price_series

        if not times:
            return lambda t: None
        series = await sol_price_series(session, min(times) - timedelta(minutes=20), max(times) + timedelta(minutes=1))

        def f(t: datetime) -> Decimal | None:
            p = price_at(series, t) if series else None     # None when no SOL price within tolerance
            return Decimal(str(p)) if p else None
        return f

    async def write(self, session: AsyncSession, evs: list[N.Ev], tks: list[N.Tk]) -> dict[str, int]:
        from app.intel.early.models import EdEvent, EdTick
        from app.intel.store import insert_ignore

        now = self.clock()
        rows = []
        for e in evs:
            r = e.row(now)
            if self.recent.seen(r["event_key"]):
                self.stats["duplicates"] += 1
                continue
            rows.append(r)
        n_ev = await insert_ignore(session, EdEvent, rows, ["event_key"])
        self.stats["duplicates"] += len(rows) - n_ev
        tks = self._tick_budget(tks)
        usd = await self._sol_usd(session, [t.ts for t in tks])
        n_tk = await insert_ignore(session, EdTick, [t.row(usd(t.ts), now) for t in tks], ["tick_key"])
        # finality: a confirmed source for a transaction upgrades the same transaction's provisional events
        confirmed = sorted({e.tx for e in evs if e.commitment == "confirmed" and e.tx})
        if confirmed:
            await session.execute(update(EdEvent).where(EdEvent.tx.in_(confirmed),
                                                        EdEvent.commitment.in_(("processed", "provider")))
                                  .values(commitment="confirmed"))
        await self._launches(session, [e for e in evs if e.kind in ("TOKEN_CREATED", "TOKEN_GRADUATED")])
        self.stats["events"] += n_ev
        self.stats["ticks"] += n_tk
        return {"events": n_ev, "ticks": n_tk}

    async def _launches(self, session: AsyncSession, evs: list[N.Ev]) -> None:
        from app.intel.early.models import EdLaunch
        from app.intel.store import insert_ignore

        created = [{"chain": e.chain, "token_address": e.token, "deployer": e.wallet,
                    "created_at": e.event_time or e.detected_at, "created_time_source": e.time_source,
                    "platform": (e.data or {}).get("platform") or "pump_fun",
                    "dev_initial_pct": _dev_pct((e.data or {}).get("initial_buy_tokens")), "outcome": "open",
                    "evidence": {"tx": e.tx, "provider": e.provider}} for e in evs if e.kind == "TOKEN_CREATED"]
        await insert_ignore(session, EdLaunch, created, ["chain", "token_address"])
        for e in evs:
            if e.kind != "TOKEN_GRADUATED":
                continue
            at = e.event_time or e.detected_at
            row = (await session.execute(select(EdLaunch).where(EdLaunch.chain == e.chain,
                                                                EdLaunch.token_address == e.token))).scalar_one_or_none()
            if row is not None and row.graduated_at is None:
                row.graduated_at, row.max_progress = at, 100.0
                row.outcome, row.outcome_known_at = "graduated", e.detected_at

    async def gaps(self, session: AsyncSession, marks: list[dict[str, Any]]) -> int:
        from app.intel.early.models import EdStreamGap
        from app.intel.store import insert_ignore

        n = 0
        for m in marks:
            at = datetime.fromtimestamp(float(m["wall"]), tz=timezone.utc)
            if m["state"] == "disconnected":
                n += await insert_ignore(session, EdStreamGap, [{
                    "source": m["source"], "started_at": at, "reason": "disconnected",
                    "detail": {"error": m.get("detail")}}], ["source", "started_at"])
            elif m["state"] == "connected":
                await session.execute(update(EdStreamGap).where(
                    EdStreamGap.source == m["source"], EdStreamGap.ended_at.is_(None),
                    EdStreamGap.started_at <= at).values(ended_at=at))
        if self.tap is not None:
            for src, d in dict(self.tap.dropped).items():
                new = d - self.dropped_seen.get(src, 0)
                if new > 0:
                    now = self.clock()
                    n += await insert_ignore(session, EdStreamGap, [{
                        "source": src, "started_at": now, "ended_at": now, "reason": "tap_overflow",
                        "detail": {"dropped_items": new}}], ["source", "started_at"])
                    self.dropped_seen[src] = d
        for minute, cnt in list(self.tick_over.items()):
            n += await insert_ignore(session, EdStreamGap, [{
                "source": "ticks", "started_at": minute, "ended_at": minute + timedelta(minutes=1),
                "reason": "tick_budget", "detail": {"ticks_not_stored": cnt}}], ["source", "started_at"])
            del self.tick_over[minute]
        self.stats["gaps"] += n
        return n

    async def on_start(self, session: AsyncSession) -> None:
        """The tap lives in memory: whatever arrived while the process was down is a coverage gap."""
        from app.intel.early.models import EdStreamGap
        from app.intel.store import checkpoint, insert_ignore

        cp = await checkpoint(session, "early:ingest")
        last = (cp.state or {}).get("last_drain_at")
        now = self.clock()
        if last:
            since = datetime.fromisoformat(last)
            if now - since > timedelta(seconds=30):
                await insert_ignore(session, EdStreamGap, [{
                    "source": s, "started_at": since, "ended_at": now, "reason": "restart",
                    "detail": {"note": "research ingestor not running; tap items in this window were not seen"}}
                    for s in TAP_SOURCES], ["source", "started_at"])
        self.started = True

    async def drain(self, session: AsyncSession) -> dict[str, int]:
        from app.intel.store import checkpoint

        if not self.started:
            await self.on_start(session)
        out = {"items": 0, "events": 0, "ticks": 0, "gaps": 0}
        if self.tap is None:
            return out
        items, marks = self.tap.drain(int(self.s.intel_discovery_drain_max))
        out.update(await self.ingest_items(session, items, marks))
        cp = await checkpoint(session, "early:ingest")
        cp.state = {**(cp.state or {}), "last_drain_at": self.clock().isoformat(), "backlog": len(self.tap.q),
                    "emitted": dict(self.tap.emitted), "dropped": dict(self.tap.dropped)}
        return out

    async def ingest_items(self, session: AsyncSession, items: list[dict[str, Any]], marks: list[dict[str, Any]]
                           ) -> dict[str, int]:
        """Normalize and write one batch of tap items (in process, or from the research bus in the worker)."""
        out = {"items": len(items), "events": 0, "ticks": 0, "gaps": 0}
        self.stats["items"] += len(items)
        evs, tks = [], []
        for i in range(0, len(items), 250):            # yield the event loop between chunks
            e, t = self.normalize(items[i:i + 250])
            evs += e
            tks += t
            await asyncio.sleep(0)
        out.update(await self.write(session, evs, tks))
        out["gaps"] = await self.gaps(session, marks)
        return out

    # ---- stored sources (persistent cursors) ----------------------------------------------------------------
    async def derive(self, session: AsyncSession, limit: int = 1000) -> dict[str, int]:
        from app.intel.models import FeatureSnapshot, PriceObservation
        from app.intel.store import checkpoint
        from app.models import WalletTrade

        out = {"snapshots": 0, "wallet_trades": 0, "price_obs": 0}
        cp = await checkpoint(session, "early:derive:snapshots")
        snaps = (await session.execute(select(FeatureSnapshot).where(FeatureSnapshot.id > int(cp.cursor or 0))
                                       .order_by(FeatureSnapshot.id).limit(limit))).scalars().all()
        evs: list[N.Ev] = []
        for s in snaps:
            evs += N.from_feature_snapshot(s)
        if snaps:
            cp.cursor = str(snaps[-1].id)
        out["snapshots"] = len(snaps)
        cp2 = await checkpoint(session, "early:derive:wallet_trades")
        trades = (await session.execute(select(WalletTrade).where(WalletTrade.id > int(cp2.cursor or 0))
                                        .order_by(WalletTrade.id).limit(limit))).scalars().all()
        from app.intel.sm.discovery import own_wallets

        mine = await own_wallets(session)            # Sirb's own trades are never research subjects
        for t in trades:
            if t.wallet not in mine:
                evs += N.from_wallet_trade(t)
        if trades:
            cp2.cursor = str(trades[-1].id)
        out["wallet_trades"] = len(trades)
        cp3 = await checkpoint(session, "early:derive:price_obs")
        obs = (await session.execute(select(PriceObservation).where(
            PriceObservation.id > int(cp3.cursor or 0), PriceObservation.liquidity_usd.is_not(None))
            .order_by(PriceObservation.id).limit(limit))).scalars().all()
        last = (cp3.state or {}).get("last_liq") or {}
        for o in obs:
            k = f"{o.chain}|{o.token_address}"
            cur = (utc(o.ts), float(o.liquidity_usd))
            if k in last:
                p = last[k]
                evs += N.from_liquidity_drop(o.chain, o.token_address, (datetime.fromisoformat(p[0]), p[1]), cur)
            last[k] = [cur[0].isoformat(), cur[1]]
        if obs:
            cp3.cursor = str(obs[-1].id)
            if len(last) > 20_000:                 # bounded state: keep the most recent tokens
                last = dict(sorted(last.items(), key=lambda kv: kv[1][0])[-20_000:])
            cp3.state = {"last_liq": last}
        out["price_obs"] = len(obs)
        await self.write(session, evs, [])
        return out


def _dev_pct(tokens: Any) -> float | None:
    try:
        return round(float(tokens) / 793_100_000 * 100, 2) if tokens is not None else None
    except (TypeError, ValueError):
        return None
