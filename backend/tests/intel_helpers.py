"""Shared helpers for the Intelligence V2 tests: a throw-away SQLite database per test, sample candidates."""

from __future__ import annotations

import asyncio
import tempfile
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Base, Chain
from app.schemas import MarketMetrics, SecurityReport, SmartMoneyInfo
from app.scoring_engine import compute_alpha_score

T0 = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


def run_db(body):
    """Run `body(session_factory)` against a fresh SQLite file database (foreign keys on, like production)."""
    async def go():
        tmp = tempfile.mkdtemp()
        eng = create_async_engine(f"sqlite+aiosqlite:///{tmp}/intel.db".replace("\\", "/"))
        from sqlalchemy import event

        @event.listens_for(eng.sync_engine, "connect")
        def _fk(dbapi_conn, _rec):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()
        async with eng.begin() as c:
            await c.run_sync(Base.metadata.create_all)
        try:
            return await body(async_sessionmaker(eng, expire_on_commit=False))
        finally:
            await eng.dispose()
    return asyncio.run(go())


def metrics(addr: str, *, chain=Chain.solana, price=1.0, liq=50_000.0, vol=20_000.0, ch_h1=10.0, ch_m5=2.0,
            buys=120, sells=60, mcap=500_000.0, created=T0 - timedelta(hours=3), dex="raydium", symbol="TKN",
            sources=("dex_boost_latest",)) -> MarketMetrics:
    return MarketMetrics(chain=chain, address=addr, symbol=symbol, name=symbol, price_usd=price, liquidity_usd=liq,
                         volume_h1=vol, price_change_h1=ch_h1, price_change_m5=ch_m5, buys_h1=buys, sells_h1=sells,
                         market_cap=mcap, pair_created_at=created, dex_id=dex, discovery_sources=list(sources))


def security(addr: str, *, fetched=T0 - timedelta(minutes=5), clean=True) -> SecurityReport:
    return SecurityReport(chain=Chain.solana, address=addr, providers=["rugcheck"], is_honeypot=False,
                          is_mintable=not clean and None, is_freezable=False if clean else None,
                          lp_locked_pct=95.0, top10_holders_pct=20.0, buy_tax=0.0, sell_tax=0.0,
                          cannot_sell_all=False, fetched_at=fetched)


def scored(m, sec=None, hits=()):
    sm = SmartMoneyInfo(tracked_wallet_hits=list(hits))
    return sm, compute_alpha_score(m, sec, sm)
