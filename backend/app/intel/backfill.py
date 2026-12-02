"""Backfill: resumable, checkpointed, budgeted, idempotent.

Three kinds of history (docs/intelligence/PROVIDER_COVERAGE.md):
  1. Retrievable      GeckoTerminal OHLCV candles of a pool (free API ~30 calls/min, shared with the scanner).
  2. Reconstructable  what Sirb's own tables already hold: score records (with components), market snapshots
                      (price, liquidity, volume, mcap, buys/sells 1h, per minute while the token passed the
                      filters, 25h after a signal), signals, wallet trades.
  3. Prospective only security flags, holder lists, smart-money holdings, buy/sell windows other than 1h,
                      boosts, discovery sources at the time: the database keeps only the LATEST security audit,
                      so a reconstructed snapshot never uses it unless it was fetched before the snapshot time.

Jobs
  legacy_import   score_records -> feature snapshots (+ research events), signals -> V1 events,
                  market_snapshots -> price points. Cursor = last id per source table.
  gecko_candles   15-minute candles for V1 / research events whose path has gaps. Cursor = last event id.
Each job stops cleanly when its request budget is spent and resumes from its checkpoint next run.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.intel import FEATURE_SCHEMA_VERSION
from app.intel import features as F
from app.intel.capture import TRACK_DAYS, TRACK_GRACE, sampled
from app.intel.lifecycle import path
from app.intel.models import FeatureSnapshot, PriceObservation, SignalEvent, State
from app.intel.ratelimit import BudgetExhausted, RateLimited, RequestBudget, with_backoff
from app.intel.store import checkpoint, dq, ids_by_key, insert_ignore

log = logging.getLogger("intel.backfill")

LEGACY_RESEARCH = ("v1_research_legacy", "1.0.0")   # survivorship-biased: kept apart from live research events
SNAP_MATCH_S = 300
MARKET_FROM_SNAPSHOT = {"price_usd": "price_usd", "liquidity_usd": "liquidity_usd", "volume_h1": "volume_h1",
                        "market_cap": "market_cap", "buys_h1": "buys_h1", "sells_h1": "sells_h1"}


def _dec(v: Any) -> Decimal | None:
    if v is None:
        return None
    d = Decimal(str(v))
    return d if d.is_finite() else None


def legacy_snapshot(token: Any, rec: Any, snap: Any | None, audit: Any | None) -> dict[str, Any]:
    """A reconstructed feature snapshot from one score record. Only fields that were stored at that time."""
    t = F.utc(rec.scored_at)
    feats: dict[str, Any] = {n: None for n in F.FEATURE_NAMES}
    prov: dict[str, Any] = {n: {"provider": "none", "fetched_at": None, "status": "not_recorded"}
                            for n in F.FEATURE_NAMES}
    if snap is not None:
        st = F.utc(snap.captured_at)
        for f, col in MARKET_FROM_SNAPSHOT.items():
            v = getattr(snap, col, None)
            feats[f] = v
            prov[f] = {"provider": "dexscreener(market_snapshots)", "fetched_at": st.isoformat(),
                       "status": "ok" if v is not None else "missing"}
        feats["vol_liq_h1"] = F._ratio(snap.volume_h1, snap.liquidity_usd)
        feats["buy_sell_ratio_h1"] = F._ratio(snap.buys_h1, snap.sells_h1)
        feats["mcap_liq"] = F._ratio(snap.market_cap, snap.liquidity_usd)
        for f in ("vol_liq_h1", "buy_sell_ratio_h1", "mcap_liq"):
            prov[f] = {"provider": "derived", "fetched_at": st.isoformat(),
                       "status": "ok" if feats[f] is not None else "missing"}
    created = F.utc(getattr(token, "pair_created_at", None))
    if created is not None and created <= t:
        feats["token_age_minutes"] = round((t - created).total_seconds() / 60, 2)
        prov["token_age_minutes"] = {"provider": "dexscreener", "fetched_at": None, "status": "ok"}
    feats["dex_id"] = getattr(token, "dex_id", None)
    feats["curve_status"] = F.curve_status(feats["dex_id"], token.address) if _cv(token.chain) == "solana" \
        else "not_curve"
    feats["hour_utc"], feats["weekday_utc"] = t.hour, t.weekday()
    for f in ("dex_id", "curve_status", "hour_utc", "weekday_utc"):
        prov[f] = {"provider": "derived", "fetched_at": None, "status": "ok" if feats[f] is not None else "missing"}
    available = t
    lookahead_blocked = False
    if audit is not None:
        at = F.utc(audit.fetched_at)
        if at is not None and at <= t:     # only an audit fetched BEFORE the score may be used
            for f in F.SECURITY_FIELDS:
                feats[f] = getattr(audit, f, None)
                prov[f] = {"provider": ",".join(audit.providers or []), "fetched_at": at.isoformat(),
                           "status": "ok" if feats[f] is not None else "missing"}
        else:
            lookahead_blocked = True
            for f in F.SECURITY_FIELDS:
                prov[f] = {"provider": "security_audits", "fetched_at": at.isoformat() if at else None,
                           "status": "not_point_in_time"}
    bd = rec.breakdown or {}
    comps: dict[str, Any] = {"security": rec.security, "momentum": rec.momentum, "smart_money": rec.smart_money}
    for cat in ("security", "momentum", "smart_money"):
        for c in ((bd.get(cat) or {}).get("components") or []):
            comps[str(c.get("key"))] = c.get("points")
    comps["data_gaps"] = list(bd.get("data_gaps") or [])
    missing = [n for n in F.FEATURE_NAMES if feats[n] is None]
    score = {"score_total": rec.total, "score_version": bd.get("version"), "score_badge":
             getattr(rec.badge, "value", rec.badge), "score_hard_fail": bd.get("hard_fail"), "score_components": comps}
    return {"snapshot_key": F.key(_cv(token.chain), token.address, t.isoformat(), FEATURE_SCHEMA_VERSION),
            "chain": _cv(token.chain), "token_address": token.address,
            "feature_schema_version": FEATURE_SCHEMA_VERSION, **score, "features": feats, "provenance": F.compact_provenance(prov),
            "missing_fields": missing, "stale_fields": [], "n_missing": len(missing),
            "content_hash": F.canonical_hash({"features": feats, **score}), "observed_at": t, "available_at": available,
            "event_time": None, "source": "legacy_import", "_lookahead_blocked": lookahead_blocked}


def _cv(chain: Any) -> str:
    return str(getattr(chain, "value", chain))


async def legacy_import(session: AsyncSession, *, batch: int = 2000, max_batches: int = 50,
                        research_min_score: int = 50, negative_rate: float = 0.05,
                        cooldown_s: int = 3600, v1_threshold: int = 75) -> dict[str, int]:
    """Reconstruct history from Sirb's own tables. Resumable: cursors per source table in the checkpoint."""
    from app.models import MarketSnapshot, ScoreRecord, SecurityAudit, Signal, Token

    cp = await checkpoint(session, "backfill:legacy_import")
    state = dict(cp.state or {})
    cp.status = "running"
    stats = {"snapshots": 0, "events": 0, "price_points": 0, "lookahead_blocked": 0, "batches": 0}
    tokens: dict[int, Any] = {}
    audits: dict[int, Any] = {}

    async def tok(tid: int):
        if tid not in tokens:
            tokens[tid] = await session.get(Token, tid)
            audits[tid] = (await session.execute(select(SecurityAudit).where(SecurityAudit.token_id == tid))
                           ).scalar_one_or_none()
        return tokens[tid], audits[tid]

    # 1) score records -> snapshots (+ legacy research events, one per token per cooldown bucket)
    last_research: dict[tuple[str, str], datetime] = {}
    for _ in range(max_batches):
        cur = int(state.get("score_records", 0))
        recs = (await session.execute(select(ScoreRecord).where(ScoreRecord.id > cur)
                                      .order_by(ScoreRecord.id).limit(batch))).scalars().all()
        if not recs:
            break
        snaps, events = [], []
        for rec in recs:
            token, audit = await tok(rec.token_id)
            if token is None:
                continue
            t = F.utc(rec.scored_at)
            ms = (await session.execute(
                select(MarketSnapshot).where(MarketSnapshot.token_id == rec.token_id,
                                             MarketSnapshot.captured_at <= t + timedelta(seconds=5),
                                             MarketSnapshot.captured_at >= t - timedelta(seconds=SNAP_MATCH_S))
                .order_by(MarketSnapshot.captured_at.desc()).limit(1))).scalar_one_or_none()
            snap = legacy_snapshot(token, rec, ms, audit)
            stats["lookahead_blocked"] += int(snap.pop("_lookahead_blocked"))
            snaps.append(snap)
            key = (_cv(token.chain), token.address)
            if rec.total >= v1_threshold:    # those are V1 signals (or cooldown repeats): covered by `signals`
                continue
            prev = last_research.get(key)
            if prev is not None and (t - prev).total_seconds() < cooldown_s:
                continue
            sid, ver = LEGACY_RESEARCH
            ek = F.key(sid, ver, key[0], key[1], int(t.timestamp()) // cooldown_s)
            weight = 1.0 if rec.total >= research_min_score else (1.0 / negative_rate if sampled(ek, negative_rate)
                                                                 else None)
            if weight is None or ms is None or not ms.price_usd:
                continue
            last_research[key] = t
            events.append({"event_key": ek, "strategy_id": sid, "strategy_version": ver, "mode": "research",
                           "decision": "rejected", "state": State.TRACKING,
                           "state_history": path([State.DISCOVERED, State.EVALUATED, State.REJECTED,
                                                  State.TRACKING], t, {State.DISCOVERED: "legacy_import"}),
                           "chain": key[0], "token_address": key[1], "symbol": token.symbol or "",
                           "score": float(rec.total), "sample_weight": weight, "signal_time": t,
                           "entry_price_usd": _dec(ms.price_usd), "entry_liquidity_usd": _dec(ms.liquidity_usd),
                           "track_until": t + timedelta(days=TRACK_DAYS) + TRACK_GRACE,
                           "_snap": snap["snapshot_key"]})
        stats["snapshots"] += await insert_ignore(session, FeatureSnapshot, snaps, ["snapshot_key"])
        ids = await ids_by_key(session, FeatureSnapshot, "snapshot_key", [s["snapshot_key"] for s in snaps])
        for e in events:
            e["feature_snapshot_id"] = ids.get(e.pop("_snap"))
        stats["events"] += await insert_ignore(session, SignalEvent, events, ["event_key"])
        state["score_records"] = recs[-1].id
        cp.state = dict(state)
        cp.cursor = f"score_records:{recs[-1].id}"
        stats["batches"] += 1
        await session.commit()

    # 2) signals -> V1 events (keyed by the legacy signal id: the same key the live capture uses)
    from app.intel.capture import V1_STRATEGY

    cur = int(state.get("signals", 0))
    sigs = (await session.execute(select(Signal).where(Signal.id > cur).order_by(Signal.id).limit(50_000)))\
        .scalars().all()
    rows = []
    for sig in sigs:
        token, _ = await tok(sig.token_id)
        if token is None:
            continue
        t = F.utc(sig.created_at)
        sid, ver = V1_STRATEGY
        snap_id = (await session.execute(select(FeatureSnapshot.id).where(
            FeatureSnapshot.chain == _cv(token.chain), FeatureSnapshot.token_address == token.address,
            FeatureSnapshot.available_at <= t, FeatureSnapshot.available_at >= t - timedelta(seconds=SNAP_MATCH_S))
            .order_by(FeatureSnapshot.available_at.desc()).limit(1))).scalar_one_or_none()
        rows.append({"event_key": F.key(sid, ver, "legacy", sig.id), "strategy_id": sid, "strategy_version": ver,
                     "mode": "production_v1", "decision": "signalled", "state": State.TRACKING,
                     "state_history": path([State.DISCOVERED, State.EVALUATED, State.SIGNALLED, State.TRACKING], t,
                                           {State.DISCOVERED: "legacy_import"}),
                     "chain": _cv(token.chain), "token_address": token.address, "symbol": token.symbol or "",
                     "score": float(sig.score), "sample_weight": 1.0, "signal_time": t,
                     "entry_price_usd": _dec(sig.price_usd), "entry_liquidity_usd": _dec((sig.payload or {})
                                                                                        .get("liquidity_usd")),
                     "legacy_signal_id": sig.id, "feature_snapshot_id": snap_id,
                     "track_until": t + timedelta(days=TRACK_DAYS) + TRACK_GRACE})
    stats["events"] += await insert_ignore(session, SignalEvent, rows, ["event_key"])
    if sigs:
        state["signals"] = sigs[-1].id

    # 3) market snapshots -> price points (only tokens that have an event)
    cur = int(state.get("market_snapshots", 0))
    tracked = {(c, a) for c, a in (await session.execute(
        select(SignalEvent.chain, SignalEvent.token_address).distinct())).all()}
    for _ in range(max_batches):
        snaps = (await session.execute(select(MarketSnapshot).where(MarketSnapshot.id > cur)
                                       .order_by(MarketSnapshot.id).limit(batch * 5))).scalars().all()
        if not snaps:
            break
        pts = []
        for ms in snaps:
            token, _ = await tok(ms.token_id)
            if token is None or (_cv(token.chain), token.address) not in tracked:
                continue
            pts.append({"chain": _cv(token.chain), "token_address": token.address, "ts": F.utc(ms.captured_at),
                        "interval_s": 0, "price_usd": _dec(ms.price_usd), "liquidity_usd": _dec(ms.liquidity_usd),
                        "present": ms.price_usd is not None, "source": "legacy_snapshot"})
        stats["price_points"] += await insert_ignore(session, PriceObservation, pts,
                                                     ["chain", "token_address", "ts", "source"])
        cur = snaps[-1].id
        state["market_snapshots"] = cur
        cp.state = dict(state)
        await session.commit()
    if stats["lookahead_blocked"]:
        dq(session, "lookahead_blocked", provider="security_audits", count=stats["lookahead_blocked"],
           detail={"why": "latest audit fetched after the score time; not used"})
    cp.state = dict(state)
    cp.status = "idle"
    await session.commit()
    return stats


CandleFetch = Callable[[str, str, int], Awaitable[list[list[float]]]]   # (chain, pool, before_ts) -> candles


async def gecko_candles(session: AsyncSession, fetch: CandleFetch, pool_of: Callable[[str, str], Awaitable[str | None]],
                        *, budget: RequestBudget, now: datetime | None = None, limit_events: int = 500,
                        sleep=None) -> dict[str, int]:
    """15-minute candles for events whose 24h path is thin. Resumable by event id; stops when the budget is spent."""
    import asyncio

    now = now or datetime.now(timezone.utc)
    cp = await checkpoint(session, "backfill:gecko_candles")
    state = dict(cp.state or {})
    cur = int(state.get("event_id", 0))
    stats = {"events": 0, "candles": 0, "skipped_covered": 0, "no_pool": 0, "errors": 0, "rate_limited": 0}
    evs = (await session.execute(select(SignalEvent).where(SignalEvent.id > cur, SignalEvent.mode != "shadow")
                                 .order_by(SignalEvent.id).limit(limit_events))).scalars().all()
    try:
        for ev in evs:
            t0 = F.utc(ev.signal_time)
            end = min(now, t0 + timedelta(hours=25))
            n = (await session.execute(select(func.count()).select_from(PriceObservation).where(
                PriceObservation.chain == ev.chain, PriceObservation.token_address == ev.token_address,
                PriceObservation.ts > t0, PriceObservation.ts <= end))).scalar() or 0
            hours = max((end - t0).total_seconds() / 3600, 0)
            if n >= hours * 30:           # >= one point per 2 minutes on average: covered enough
                stats["skipped_covered"] += 1
                state["event_id"] = ev.id
                continue
            pool = await pool_of(ev.chain, ev.token_address)
            if not pool:
                stats["no_pool"] += 1
                dq(session, "coverage_gap", provider="geckoterminal", chain=ev.chain, token=ev.token_address,
                   detail={"why": "no pool address", "event": ev.id})
                state["event_id"] = ev.id
                continue

            def _retry(attempt, exc):
                if isinstance(exc, RateLimited):
                    stats["rate_limited"] += 1

            try:
                candles = await with_backoff(lambda: fetch(ev.chain, pool, int(end.timestamp())), budget=budget,
                                             attempts=4, on_retry=_retry, sleep=sleep or asyncio.sleep)
            except BudgetExhausted:
                raise
            except Exception as e:
                stats["errors"] += 1
                dq(session, "provider_error", provider="geckoterminal", chain=ev.chain, token=ev.token_address,
                   detail={"error": repr(e)[:200]})
                state["event_id"] = ev.id
                continue
            rows = []
            for c in candles:
                ts = datetime.fromtimestamp(int(c[0]), tz=timezone.utc)
                if ts < t0 - timedelta(minutes=15) or ts > end:
                    continue
                rows.append({"chain": ev.chain, "token_address": ev.token_address, "ts": ts, "interval_s": 900,
                             "price_usd": _dec(c[4]), "high_usd": _dec(c[2]), "low_usd": _dec(c[3]),
                             "liquidity_usd": None, "present": True, "source": "gecko_15m"})
            stats["candles"] += await insert_ignore(session, PriceObservation, rows,
                                                    ["chain", "token_address", "ts", "source"])
            if not rows:
                dq(session, "coverage_gap", provider="geckoterminal", chain=ev.chain, token=ev.token_address,
                   detail={"why": "no candles in window", "event": ev.id})
            stats["events"] += 1
            state["event_id"] = ev.id
            cp.state = dict(state)
            await session.commit()
    except BudgetExhausted:
        log.info("gecko backfill: budget spent at event %s; resumes from the checkpoint", state.get("event_id"))
        stats["budget_exhausted"] = 1
    cp.state = dict(state)
    cp.cursor = f"event:{state.get('event_id', 0)}"
    cp.requests_used = (cp.requests_used or 0) + budget.used
    await session.commit()
    return stats


async def coverage_report(session: AsyncSession) -> dict[str, Any]:
    """Per strategy: events, events with any price after entry, horizons complete / unavailable / pending."""
    from app.intel.models import IntelSignalOutcome

    out: dict[str, Any] = {}
    for sid, mode, n in (await session.execute(
            select(SignalEvent.strategy_id, SignalEvent.mode, func.count()).group_by(SignalEvent.strategy_id,
                                                                                    SignalEvent.mode))).all():
        out[sid] = {"mode": mode, "events": n, "horizons": {}}
    for sid, hz, st, n in (await session.execute(
            select(SignalEvent.strategy_id, IntelSignalOutcome.horizon, IntelSignalOutcome.status, func.count())
            .join(SignalEvent, SignalEvent.id == IntelSignalOutcome.signal_event_id)
            .group_by(SignalEvent.strategy_id, IntelSignalOutcome.horizon, IntelSignalOutcome.status))).all():
        out.setdefault(sid, {"events": 0, "horizons": {}})["horizons"].setdefault(hz, {})[st] = n
    span = (await session.execute(select(func.min(SignalEvent.signal_time), func.max(SignalEvent.signal_time)))).one()
    return {"strategies": out, "first_event": span[0].isoformat() if span[0] else None,
            "last_event": span[1].isoformat() if span[1] else None}
