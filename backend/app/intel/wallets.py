"""Daily point-in-time wallet performance snapshots from the tracked wallets' trades (wallet_trades).

Only trades detected at or before the snapshot time count, so a snapshot dated D says what was known on D (the
input for Smart Money Intelligence V2). One row per (chain, wallet, window, day): re-running a day adds nothing.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.intel.store import insert_ignore


def wallet_rows(trades: list[Any], at: datetime, window_days: int) -> list[dict[str, Any]]:
    since = at - timedelta(days=window_days)
    agg: dict[tuple[str, str], dict[str, Any]] = {}
    for t in trades:
        seen = t.detected_at if t.detected_at.tzinfo else t.detected_at.replace(tzinfo=timezone.utc)
        if not (since < seen <= at):
            continue
        chain = str(getattr(t.chain, "value", t.chain))
        a = agg.setdefault((chain, t.wallet), {"trades": 0, "closed": 0, "wins": 0, "pnl": Decimal(0),
                                                "tokens": set()})
        a["trades"] += 1
        a["tokens"].add(t.token_address)
        if (t.side or "buy") == "sell" and t.pnl_usd is not None:
            a["closed"] += 1
            a["wins"] += int(t.pnl_usd > 0)
            a["pnl"] += Decimal(str(t.pnl_usd))
    day = at.date().isoformat()
    return [{"chain": c, "wallet": w, "window_days": window_days, "bucket": day, "trades": a["trades"],
             "closed_trades": a["closed"], "wins": a["wins"], "realized_pnl_usd": a["pnl"],
             "stats": {"tokens": len(a["tokens"]), "win_rate": round(a["wins"] / a["closed"], 4) if a["closed"]
                       else None},
             "source": "wallet_trades", "observed_at": at} for (c, w), a in agg.items()]


async def snapshot_wallets(session: AsyncSession, at: datetime | None = None,
                           windows: tuple[int, ...] = (7, 30)) -> int:
    from app.intel.models import WalletPerformanceSnapshot
    from app.models import WalletTrade

    at = at or datetime.now(timezone.utc)
    since = at - timedelta(days=max(windows))
    trades = (await session.execute(select(WalletTrade).where(WalletTrade.detected_at > since,
                                                              WalletTrade.detected_at <= at))).scalars().all()
    n = 0
    for w in windows:
        n += await insert_ignore(session, WalletPerformanceSnapshot, wallet_rows(trades, at, w),
                                 ["chain", "wallet", "window_days", "bucket"])
    return n
