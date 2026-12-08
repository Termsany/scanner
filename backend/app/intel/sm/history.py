"""One-time import of the V1 tracker's trade history into Smart Money V2 (research database only).

Why: the live hand-over only started on 2026-12-07, and every V1 wallet is `outcome_conditioned` (picked from
rallies), so only trades after its `first_observed_at` count as evidence. Research set that anchor to the moment it
first saw the wallet, while production had been tracking it for weeks. The tracker records a wallet's trades only
from the moment it starts tracking it, so every one of those trades is forward evidence from production's pick.

What it does:
  1. Imports the exported rows (deploy/research/export_wallet_trades.sql) through the same path as the live hand-over
     (worker.trade_row -> sm.engine.import_trade_rows): idempotent by tx_key, Sirb's own wallets removed again.
  2. Moves `first_observed_at` of an outcome-conditioned wallet back to production's `tracked_since` when that is
     earlier, and records each move as a data-quality event. Never forward, never for other wallets.

Point in time: registry transitions take effect when they are evaluated (now), never backdated, and scores already
written are not recomputed; each movement keeps the production detection time it had. Nothing here can trade.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import datetime
from typing import Any

BATCH = 500


async def move_anchors(sf: Any, tracked: dict[tuple[str, str], datetime], now: datetime) -> int:
    from sqlalchemy import select

    from app.intel.features import utc
    from app.intel.sm.models import SmWallet
    from app.intel.store import dq

    if not tracked:
        return 0
    moved = 0
    async with sf() as session:
        addrs = sorted({a for _, a in tracked})
        ws = (await session.execute(select(SmWallet).where(SmWallet.address.in_(addrs)))).scalars().all()
        for w in ws:
            ts = tracked.get((w.chain, w.address))
            if ts is None or not w.outcome_conditioned or ts > now:
                continue
            old = utc(w.first_observed_at)
            if ts < old:
                w.first_observed_at = ts
                moved += 1
                dq(session, "sm_anchor_moved", provider="sm_history", chain=w.chain, count=1,
                   detail={"wallet": w.address, "from": old.isoformat(), "to": ts.isoformat(),
                           "why": "production tracked_since (forward evidence from the V1 pick)"})
        await session.commit()
    return moved


async def import_history(sf: Any, lines: Iterable[str], now: datetime, *, batch: int = BATCH) -> dict[str, int]:
    from app.intel.sm.engine import import_trade_rows
    from app.intel.worker import _ts, trade_row

    stats = {"lines": 0, "rows": 0, "invalid": 0, "movements": 0, "batches": 0, "wallets": 0, "anchors_moved": 0}
    tracked: dict[tuple[str, str], datetime] = {}
    buf: list[dict[str, Any]] = []

    async def flush() -> None:
        rows = [r for r in (trade_row(t) for t in buf) if r is not None]
        stats["invalid"] += len(buf) - len(rows)
        if rows:
            sources = {(r.chain, r.wallet): r.source for r in rows}
            async with sf() as session:
                stats["movements"] += await import_trade_rows(session, rows, sources, now)
                await session.commit()
        stats["rows"] += len(rows)
        stats["batches"] += 1
        buf.clear()

    for line in lines:
        line = line.strip()
        if not line:
            continue
        stats["lines"] += 1
        try:
            t = json.loads(line)
            if not isinstance(t, dict):
                raise TypeError("not an object")
            ts = _ts(t.get("tracked_since"))
        except (ValueError, TypeError):
            stats["invalid"] += 1
            continue
        if ts is not None and t.get("wallet"):
            k = (str(t.get("chain") or "solana"), str(t["wallet"]))
            tracked[k] = min(tracked.get(k, ts), ts)
        buf.append(t)
        if len(buf) >= batch:
            await flush()
    if buf:
        await flush()
    stats["wallets"] = len(tracked)
    stats["anchors_moved"] = await move_anchors(sf, tracked, now)
    return stats
