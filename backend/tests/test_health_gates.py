"""Phase 9 §13: research-only health gates."""

import asyncio
from datetime import datetime, timedelta, timezone

from app.intel import health


def test_all_ok_and_unknown_is_not_ok():
    r = health.evaluate({})
    assert r["status"] == "OK" and r["research_action"] == "none"
    assert set(r["unknown"]) == set(health.ACTIONS)          # nothing known -> every check UNKNOWN, never healthy
    assert all(c["status"] == "UNKNOWN" for c in r["checks"].values())


def test_thresholds_and_actions():
    r = health.evaluate({"queue_depth": 600.0, "db_latency_ms": 20.0})
    assert r["checks"]["queue_depth"]["status"] == "WARN" and r["research_action"] == "none"
    r = health.evaluate({"queue_depth": 2000.0})
    assert r["status"] == "FAIL" and r["research_action"] == "throttle" and "queue_depth" in r["reasons"][0]
    r = health.evaluate({"queue_depth": 2000.0, "scanner_cycle_p95_s": 120.0})
    assert r["research_action"] == "pause"
    r = health.evaluate({"tick_coverage": 0.5})              # lower is worse; report only
    assert r["checks"]["tick_coverage"]["status"] == "FAIL" and r["research_action"] == "none"
    assert "research only" in r["scope"]


def test_collect_on_sqlite_and_worker_gate(tmp_path):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.db import Base
    from app.intel.store import dq
    from app.models import ScannerRun

    async def go():
        eng = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'h.db'}")
        async with eng.begin() as c:
            await c.run_sync(Base.metadata.create_all)
        sf = async_sessionmaker(eng, expire_on_commit=False)
        now = datetime.now(timezone.utc)
        async with sf() as s:
            for i in range(10):
                st = now - timedelta(minutes=1 + i)
                s.add(ScannerRun(started_at=st, finished_at=st + timedelta(seconds=100 if i < 3 else 10), ok=i != 0))
            dq(s, "rate_limited", provider="x", count=40)
            await s.commit()
        async with sf() as s:
            m = await health.collect(s, now=now, worker_status={"at": now.timestamp() - 5, "rss_mb": 100.0},
                                     queue={"depth": {"capture": 3}, "quotes": {"ok": 1, "unavailable": 3}})
        assert m["scanner_cycle_p95_s"] == 100.0 and m["scanner_error_rate"] == 0.1
        assert m["rate_limited_15m"] == 40.0 and m["queue_depth"] == 3.0 and m["quote_unavailable_share"] == 0.75
        assert m["db_latency_ms"] is not None and m["outcome_backlog"] == 0.0 and m["tick_coverage"] == 1.0
        r = health.evaluate(m)
        assert r["research_action"] == "pause"                   # scanner p95 100 s > 90 s

        from app.config import Settings
        from app.intel.bus import MemoryBus
        from app.intel.worker import ResearchWorker

        w = ResearchWorker(Settings(_env_file=None), MemoryBus(), sf, jobs=[])
        reason = await w.gate_reason(now=now)
        assert reason and reason.startswith("health gate pause") and w.status()["health_gates"]["status"] == "FAIL"
        await eng.dispose()

    asyncio.run(go())


def test_oldest_pending_age_feeds_the_queue_age_gate():
    from app.config import Settings
    from app.intel.bus import Consumer, MemoryBus, Message

    async def go():
        bus = MemoryBus()
        s = Settings(_env_file=None)

        async def h(m):
            return None
        c = Consumer(bus, s, "capture", h, consumer="c1")
        assert await c.oldest_age_s() == 0.0
        bus._now_ms = lambda: 1_000_000
        await bus.add(c.stream, Message("capture", "k1", {"n": 1}, epoch="e", seq=1).fields())
        assert await c.oldest_age_s(now_ms=1_700_000) == 700.0
        r = health.evaluate({"queue_oldest_age_s": await c.oldest_age_s(now_ms=1_700_000)})
        assert r["checks"]["queue_oldest_age_s"]["status"] == "FAIL" and r["research_action"] == "throttle"

    asyncio.run(go())
