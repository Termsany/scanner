"""Scanner-process side of research isolation (INTEL_WORKER_MODE=remote, Phase 7).

The scanner worker keeps only three research duties, all bounded and non-blocking:
* hand each cycle's capture to the research bus (RemoteCapture.submit: a deque append);
* forward the discovery tap (the read-only copy of the curve / graduation feeds) to the bus every
  INTEL_BUS_TAP_SECONDS, in batches of INTEL_BUS_TAP_BATCH items;
* forward new V1 tracker trades (INTEL_TRADES_HANDOVER_ENABLED, TradeForwarder), own wallets removed.

Everything else (writes, queries, outcome pricing, Smart Money, early discovery, Alpha V2) runs in the research
worker process. With every research flag off nothing here starts.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

log = logging.getLogger("intel.remote")


class TapForwarder:
    def __init__(self, tap: Any, publisher: Any, settings: Any) -> None:
        self.tap = tap
        self.pub = publisher
        self.s = settings
        self._dropped_sent: dict[str, int] = {}
        self._emitted_sent: dict[str, int] = {}
        self.batches = 0

    def _delta(self, now: dict[str, int], sent: dict[str, int]) -> dict[str, int]:
        out = {}
        for k, v in now.items():
            d = v - sent.get(k, 0)
            if d:
                out[k] = d
            sent[k] = v
        return out

    def forward_once(self) -> int:
        """Drain up to a few batches into the publisher's queue. Pure memory work, no I/O."""
        n = 0
        batch = max(1, int(self.s.intel_bus_tap_batch))
        for _ in range(8):
            items, marks = self.tap.drain(batch)
            dropped = self._delta(dict(self.tap.dropped), self._dropped_sent)
            emitted = self._delta(dict(self.tap.emitted), self._emitted_sent)
            if not items and not marks and not dropped:
                break
            first = items[0]["seq"] if items else 0
            body = {"items": items, "marks": marks, "tap_dropped": dropped, "tap_emitted": emitted}
            self.pub.submit("tap", f"tap:{self.pub.epoch}:{first}:{len(items)}", lambda b=body: b)
            self.batches += 1
            n += len(items)
            if len(items) < batch:
                break
        return n

    async def run_forever(self) -> None:
        while True:
            try:
                self.forward_once()
            except Exception:
                log.exception("tap forward failed")
            await asyncio.sleep(float(self.s.intel_bus_tap_seconds))


# columns of a wallet_trades row that research may receive (no wallet label, no PnL, no Telegram state)
TRADE_FIELDS = ("id", "chain", "wallet", "token_address", "tx_hash", "amount", "usd_value", "price_usd",
                "liquidity_usd", "side", "kind", "block_time", "detected_at")


class TradeForwarder:
    """Forwards new V1 tracker trades to the research bus (INTEL_TRADES_HANDOVER_ENABLED, off by default).

    Bounded and read-only: every `intel_bus_trades_seconds` one primary-key range read (`id > cursor`, at most
    `intel_bus_trades_batch` rows, a few batches at most) on research's own small pool, then a publisher submit (a
    deque append). Sirb's own trading wallets (trading_accounts.pubkey, refreshed every 10 minutes) are removed here,
    before anything leaves production, and counted. The cursor lives in memory: after a restart the last
    `intel_bus_trades_backfill_hours` are sent again and the research side drops the duplicates (unique tx keys).
    A message the publisher drops is counted and reported to the worker as a gap, like every other stream."""

    OWN_REFRESH_S = 600.0
    MAX_BATCHES = 5

    def __init__(self, sf: Any, publisher: Any, settings: Any) -> None:
        self.sf = sf
        self.pub = publisher
        self.s = settings
        self.cursor: int | None = None
        self._own: set[str] = set()
        self._sources: dict[tuple[str, str], str] = {}
        self._own_at = -1e18
        self.stats = {"forwarded": 0, "excluded_own": 0, "batches": 0, "errors": 0}

    async def _refresh(self, session: Any, now: float) -> None:
        if now - self._own_at < self.OWN_REFRESH_S:
            return
        from sqlalchemy import select

        from app.models import SmartWallet, TradingAccount

        self._own = {p for (p,) in (await session.execute(select(TradingAccount.pubkey))).all() if p}
        self._sources = {(str(getattr(c, "value", c)), a): str(getattr(src, "value", src))
                         for c, a, src in (await session.execute(
                             select(SmartWallet.chain, SmartWallet.address, SmartWallet.source))).all()}
        self._own_at = now

    async def _start_cursor(self, session: Any) -> int:
        from datetime import datetime, timedelta, timezone

        from sqlalchemy import func, select

        from app.models import WalletTrade

        since = datetime.now(timezone.utc) - timedelta(hours=float(self.s.intel_bus_trades_backfill_hours))
        first = (await session.execute(select(func.min(WalletTrade.id)).where(WalletTrade.detected_at >= since)))\
            .scalar()
        if first is not None:
            return int(first) - 1
        last = (await session.execute(select(func.max(WalletTrade.id)))).scalar()
        return int(last or 0)

    @staticmethod
    def row(r: Any, source: str | None) -> dict[str, Any]:
        out = {k: getattr(r, k, None) for k in TRADE_FIELDS}
        out["chain"] = str(getattr(r.chain, "value", r.chain))
        out["source"] = source or "tracked"
        return out

    async def forward_once(self, now: float | None = None) -> int:
        import time as _t

        from sqlalchemy import select

        from app.models import WalletTrade

        now = _t.monotonic() if now is None else now
        batch = max(1, int(self.s.intel_bus_trades_batch))
        n = 0
        async with self.sf() as session:
            await self._refresh(session, now)
            if self.cursor is None:
                self.cursor = await self._start_cursor(session)
            for _ in range(self.MAX_BATCHES):
                rows = (await session.execute(select(WalletTrade).where(WalletTrade.id > self.cursor)
                                              .order_by(WalletTrade.id).limit(batch))).scalars().all()
                if not rows:
                    break
                keep = [r for r in rows if r.wallet not in self._own]
                excluded = len(rows) - len(keep)
                first, last = int(rows[0].id), int(rows[-1].id)
                body = {"trades": [self.row(r, self._sources.get((str(getattr(r.chain, "value", r.chain)),
                                                                   r.wallet))) for r in keep],
                        "first_id": first, "last_id": last, "excluded_own": excluded}
                self.pub.submit("trades", f"trades:{first}:{last}", lambda b=body: b)
                self.cursor = last
                self.stats["batches"] += 1
                self.stats["forwarded"] += len(keep)
                self.stats["excluded_own"] += excluded
                n += len(keep)
                if len(rows) < batch:
                    break
            await session.rollback()               # read-only
        return n

    async def run_forever(self) -> None:
        while True:
            try:
                await self.forward_once()
            except Exception:
                self.stats["errors"] += 1
                log.exception("trade hand-over failed (the scanner is unaffected)")
            await asyncio.sleep(float(self.s.intel_bus_trades_seconds))


def remote_enabled(settings: Any) -> bool:
    return str(getattr(settings, "intel_worker_mode", "remote")) == "remote"


def research_wanted(settings: Any) -> bool:
    return bool(settings.intel_capture_enabled or settings.intel_discovery_enabled
                or getattr(settings, "intel_trades_handover_enabled", False))


def make_publisher(settings: Any, bus: Any = None) -> Any | None:
    """None when no research hand-over is needed or no Redis is configured (then research capture is off and
    the reason is logged: the scanner never falls back to running research on its own loop)."""
    from app.intel.bus import Publisher, bus_from_settings

    if not research_wanted(settings):
        return None
    if bus is None:
        from app.config import RedisCredentialsError

        try:
            bus = bus_from_settings(settings)
        except RedisCredentialsError as e:
            log.error("research hand-over is off: Redis credentials unusable (%s); the scanner is unaffected", e)
            return None
    if bus is None:
        log.warning("INTEL_WORKER_MODE=remote needs REDIS_URL; research hand-over is off (scanner unaffected)")
        return None
    return Publisher(bus, settings)
