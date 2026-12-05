"""Incremental wallet history sync (Solana RPC), for wallets the registry is observing.

Per wallet: getSignaturesForAddress back to the last seen signature (checkpoint `sm:sync:<chain>:<wallet>`), at
most INTEL_SM_HISTORY_PAGES pages and INTEL_SM_HISTORY_DAYS back on the first sync; then getTransaction for each new
signature (oldest first), parsed into movements with exact units. Every RPC call takes a slot from the shared
per-minute budget below its scanner reserve, and a circuit breaker stops the sync after repeated failures. A wallet
that sends more than INTEL_SM_MAX_TX_PER_DAY is not synced further (bot; classified elsewhere).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.intel.features import utc
from app.intel.sm.providers import CircuitBreaker, SharedBudget
from app.intel.sm.reconstruct import WSOL, classify, movement_rows, parse_solana_tx

Rpc = Callable[[str, list[Any]], Awaitable[Any]]
PAGE = 100
SOL_PRICE_TOLERANCE_S = 900


async def record_sol_price(session: AsyncSession, price: float | None, at: datetime, source: str = "jupiter") -> None:
    from app.intel.models import PriceObservation
    from app.intel.store import insert_ignore

    if not price:
        return
    await insert_ignore(session, PriceObservation, [{
        "chain": "solana", "token_address": WSOL, "ts": at.replace(microsecond=0), "interval_s": 0,
        "price_usd": Decimal(str(price)), "present": True, "source": source}],
        ["chain", "token_address", "ts", "source"])          # = uq_intel_px


async def sol_price_series(session: AsyncSession, start: datetime, end: datetime) -> list[tuple[datetime, Decimal]]:
    from app.intel.models import PriceObservation as P

    rows = (await session.execute(select(P.ts, P.price_usd).where(
        P.chain == "solana", P.token_address == WSOL, P.ts >= start - timedelta(seconds=SOL_PRICE_TOLERANCE_S),
        P.ts <= end + timedelta(seconds=SOL_PRICE_TOLERANCE_S)).order_by(P.ts))).all()
    return [(utc(t), p) for t, p in rows if p is not None]


def price_at(series: list[tuple[datetime, Decimal]], t: datetime,
             tol_s: float = SOL_PRICE_TOLERANCE_S) -> Decimal | None:
    best = None
    for ts, p in series:
        d = abs((ts - t).total_seconds())
        if d <= tol_s and (best is None or d < best[0]):
            best = (d, p)
    return best[1] if best else None


class WalletSync:
    def __init__(self, settings: Any, rpc: Rpc, budget: SharedBudget | None, breaker: CircuitBreaker | None = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self.s = settings
        self.rpc = rpc
        self.budget = budget
        self.breaker = breaker or CircuitBreaker()
        self.clock = clock
        self.calls = 0
        self.refused = 0

    async def _call(self, method: str, params: list[Any]) -> Any:
        if not self.breaker.allow():
            raise RuntimeError("circuit open")
        if self.calls >= self.s.intel_sm_sync_max_calls:
            raise RuntimeError("run budget used")
        if self.budget is not None and not await self.budget.try_take("research"):
            self.refused += 1
            raise RuntimeError("provider budget: scanner reserve reached")
        self.calls += 1
        try:
            out = await self.rpc(method, params)
        except Exception:
            self.breaker.failure()
            raise
        self.breaker.success()
        return out

    async def sync_wallet(self, session: AsyncSession, chain: str, wallet: str) -> dict[str, Any]:
        from app.intel.sm.models import SmWalletTx
        from app.intel.store import checkpoint, insert_ignore

        if chain != "solana":
            return {"skipped": "only Solana history sync is implemented"}
        cp = await checkpoint(session, f"sm:sync:{chain}:{wallet}"[:64])
        now = self.clock()
        first = cp.cursor is None
        depth_start = now - timedelta(days=self.s.intel_sm_history_days)
        sigs: list[dict[str, Any]] = []
        before = None
        for _ in range(self.s.intel_sm_history_pages):
            opts: dict[str, Any] = {"limit": PAGE}
            if cp.cursor:
                opts["until"] = cp.cursor
            if before:
                opts["before"] = before
            page = await self._call("getSignaturesForAddress", [wallet, opts]) or []
            if not page:
                break
            sigs += page
            before = page[-1]["signature"]
            oldest = page[-1].get("blockTime")
            if len(page) < PAGE or (first and oldest and datetime.fromtimestamp(oldest, tz=timezone.utc) < depth_start):
                break
        sigs = [x for x in sigs if not x.get("blockTime")
                or datetime.fromtimestamp(x["blockTime"], tz=timezone.utc) >= depth_start]
        if sigs:
            span = max(1.0, (sigs[0].get("blockTime") or 0) - (sigs[-1].get("blockTime") or 0)) / 86400
            if len(sigs) >= PAGE and len(sigs) / span > self.s.intel_sm_max_tx_per_day:
                cp.state = {**(cp.state or {}), "bot_like": True, "tx_per_day": round(len(sigs) / span, 1)}
                cp.cursor = sigs[0]["signature"]
                return {"bot_like": True, "signatures": len(sigs)}
        series = await sol_price_series(session, depth_start, now)
        rows: list[dict[str, Any]] = []
        for x in reversed(sigs):                          # oldest first
            t = datetime.fromtimestamp(x["blockTime"], tz=timezone.utc) if x.get("blockTime") else now
            tx = await self._call("getTransaction", [x["signature"], {"encoding": "jsonParsed",
                                                                      "maxSupportedTransactionVersion": 0}])
            wtx = parse_solana_tx(tx, wallet, detected_at=max(now, t), native_usd=price_at(series, t))
            if wtx is None:
                continue
            if price_at(series, t) is None:
                wtx.flags.append("native_price_unknown")
            rows += movement_rows(classify(wtx))
        n = await insert_ignore(session, SmWalletTx, rows, ["tx_key"])
        if sigs:                 # an exception above leaves the cursor alone: the next run fetches it again
            cp.cursor = sigs[0]["signature"]
        cp.requests_used = (cp.requests_used or 0) + self.calls
        cp.heartbeat_at = now
        return {"signatures": len(sigs), "movements": n, "calls": self.calls}
