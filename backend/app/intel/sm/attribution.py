"""Wallet outcome attribution: every tracked wallet buy becomes one research event, measured by the same outcome
engine as V1 signals, with what was known at the time it was detected.

Per entry (unique per chain | wallet | token | tx: re-running adds nothing):
  trade_time (on chain), detected_at (Sirb saw it), the wallet's registry state and V2 score as of detected_at,
  whether V1 had it enabled, its cluster as of detected_at, the token's point-in-time feature snapshot, and the
  n-th entry of this wallet in this token (repeat buys are kept and marked, not counted as new evidence).
The research event (strategy `sm_wallet_entry`) starts at detected_at with the price Sirb saw then: its outcome is
what a copier at detection time would have got, before costs. Copy-adjusted outcomes are added by copyability.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.intel.features import key, utc
from app.intel.lifecycle import path
from app.intel.models import State

STRATEGY = ("sm_wallet_entry", "1.0.0")
TRACK_DAYS = 7


def _d(v: Any) -> Decimal | None:
    if v is None:
        return None
    try:
        d = Decimal(str(v))
    except Exception:
        return None
    return d if d.is_finite() else None


async def attribute_trades(session: AsyncSession, settings: Any, *, since_id: int = 0, limit: int = 2000,
                           now: datetime | None = None, pacer: Any = None) -> dict[str, int]:
    """Batched: registry events, metrics, clusters, earlier entries and snapshots are each read once per batch
    and looked up per trade as of its detection time (app.intel.sm.pit)."""
    from bisect import bisect_right

    from app.intel.models import FeatureSnapshot, SignalEvent
    from app.intel.sm.models import SmWalletEntry
    from app.intel.sm.pit import AsOf, ClusterIndex, metrics_index
    from app.intel.sm.registry import S, events_for, state_at
    from app.intel.store import ids_by_key, insert_ignore
    from app.models import SmartWallet, WalletTrade

    now = now or datetime.now(timezone.utc)
    trades = (await session.execute(select(WalletTrade).where(WalletTrade.id > since_id).order_by(WalletTrade.id)
                                    .limit(limit))).scalars().all()
    stats = {"trades": len(trades), "entries": 0, "events": 0, "skipped": 0, "last_id": since_id}
    if not trades:
        return stats
    stats["last_id"] = trades[-1].id
    from app.intel.sm.discovery import own_wallets

    mine = await own_wallets(session)
    buys = []
    for t in trades:
        if (t.side or "buy") != "buy" or (t.kind or "buy") != "buy" or t.wallet in mine:
            continue
        det = utc(t.detected_at)
        if det is None or det > now:
            stats["skipped"] += 1
            continue
        buys.append((str(getattr(t.chain, "value", t.chain)), det, t))
    v1 = {(str(getattr(w.chain, "value", w.chain)), w.address): w for w in
          (await session.execute(select(SmartWallet))).scalars().all()}
    entries, events = [], []
    for chain in sorted({c for c, _, _ in buys}):
        part = sorted([(d, t) for c, d, t in buys if c == chain], key=lambda x: (x[0], x[1].id))
        if not part:
            continue
        wallets = sorted({t.wallet for _, t in part})
        tokens = sorted({t.token_address for _, t in part})
        lo, hi = part[0][0], part[-1][0]
        evs = await events_for(session, chain, wallets, until=hi)
        mets = await metrics_index(session, chain, wallets, hi)
        clusters = await ClusterIndex.load(session, chain, hi)
        earlier = AsOf()                       # entries already stored, by (wallet, token)
        existing: set[str] = set()
        snaps = AsOf()                         # feature snapshots by token, by availability
        for i in range(0, len(tokens), 500):
            chunk = tokens[i:i + 500]
            for w, tok, d, ekey in (await session.execute(select(
                    SmWalletEntry.wallet, SmWalletEntry.token_address, SmWalletEntry.detected_at,
                    SmWalletEntry.entry_key).where(
                    SmWalletEntry.chain == chain, SmWalletEntry.token_address.in_(chunk),
                    SmWalletEntry.wallet.in_(wallets), SmWalletEntry.detected_at <= hi))).all():
                earlier.add((w, tok), utc(d), True)
                existing.add(ekey)
            for tok, av, sid in (await session.execute(select(
                    FeatureSnapshot.token_address, FeatureSnapshot.available_at, FeatureSnapshot.id).where(
                    FeatureSnapshot.chain == chain, FeatureSnapshot.token_address.in_(chunk),
                    FeatureSnapshot.available_at <= hi,
                    FeatureSnapshot.available_at >= lo - timedelta(hours=1)))).all():
                snaps.add(tok, utc(av), (utc(av), sid))
        earlier.freeze()
        snaps.freeze()
        stored_keys = set()
        batch_seen: dict[tuple[str, str], list[datetime]] = {}
        for det, t in part:
            if pacer is not None:
                await pacer.tick()
            st = state_at(evs.get(t.wallet, []), det)
            met = (mets.get(t.wallet, det) or (None,))[0]
            snap_cl = await clusters.at(det)
            cl = snap_cl.member_of.get(t.wallet) if snap_cl is not None else None
            ek_entry = key(chain, t.wallet, t.token_address, t.tx_hash)
            if ek_entry in stored_keys:
                continue
            stored_keys.add(ek_entry)
            same = batch_seen.setdefault((t.wallet, t.token_address), [])
            prior = earlier.count_before((t.wallet, t.token_address), det) + bisect_right(
                sorted(same), det - timedelta(microseconds=1))
            if ek_entry not in existing:       # stored ones are already counted by `earlier`
                same.append(det)
            sv = snaps.get(t.token_address, det)
            snap = sv[1] if sv and sv[0] >= det - timedelta(hours=1) else None
            w1 = v1.get((chain, t.wallet))
            v1_on = bool(w1 and w1.enabled and utc(w1.created_at) and utc(w1.created_at) <= det)
            ek = key(STRATEGY[0], STRATEGY[1], chain, t.token_address, t.wallet, t.tx_hash)
            entries.append({
                "entry_key": ek_entry, "chain": chain, "wallet": t.wallet,
                "token_address": t.token_address, "tx_hash": t.tx_hash, "trade_time": utc(t.block_time),
                "detected_at": det, "wallet_state": st, "eligible": st in S.ELIGIBLE, "v1_registry": v1_on,
                "score_at_entry": met, "cluster_key": cl, "nth_entry": prior + 1, "size_usd": _d(t.usd_value),
                "price_usd": _d(t.price_usd), "liquidity_usd": _d(t.liquidity_usd), "feature_snapshot_id": snap,
                "_event_key": ek})
            if t.price_usd and prior == 0 and settings.intel_sm_attribution_events:
                events.append({
                    "event_key": ek, "strategy_id": STRATEGY[0], "strategy_version": STRATEGY[1], "mode": "research",
                    "decision": "signalled", "state": State.TRACKING,
                    "state_history": path([State.DISCOVERED, State.EVALUATED, State.SIGNALLED, State.TRACKING], det),
                    "chain": chain, "token_address": t.token_address, "symbol": (t.symbol or "")[:64],
                    "score": met, "sample_weight": 1.0, "signal_time": det, "entry_price_usd": _d(t.price_usd),
                    "entry_liquidity_usd": _d(t.liquidity_usd), "feature_snapshot_id": snap,
                    "track_until": det + timedelta(days=TRACK_DAYS, hours=1)})
    stats["events"] = await insert_ignore(session, SignalEvent, events, ["event_key"])
    ids = await ids_by_key(session, SignalEvent, "event_key", [e["_event_key"] for e in entries])
    for e in entries:
        e["signal_event_id"] = ids.get(e.pop("_event_key"))
    stats["entries"] = await insert_ignore(session, SmWalletEntry, entries, ["entry_key"])
    return stats
