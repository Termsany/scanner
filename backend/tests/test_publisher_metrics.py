"""Research publisher observability (docs/intelligence/PUBLISHER_METRICS.md): the scanner side of the hand-over
measures itself on real traffic and reports outside any benchmark. Covers:
- hand-over p50 / p95 / p99, local queue depth and oldest message age;
- drops by reason (local overflow, stream backlog overflow, publish failures, build errors);
- the metrics written to Redis with a TTL, and the worker reading them (drop share over the last minute);
- sequence gaps and throttling as health checks;
- FAIL checks becoming pipeline_alert rows (rate-limited), the /api/research/pipeline view, and the host
  watchdog's research checks.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import func, select

from tests.intel_helpers import run_db
from tests.test_research_worker import S, count, worker

ROOT = Path(__file__).resolve().parents[2]


def _pub(bus, **kw):
    from app.intel.bus import Publisher

    return Publisher(bus, S(**kw))


# ---- percentiles and the producer's own metrics -------------------------------------------------------------
def test_percentiles_nearest_rank_and_small_samples():
    from app.intel.bus import percentiles

    assert percentiles([]) == {"n": 0, "p50": None, "p95": None, "p99": None, "max": None}
    assert percentiles([5.0] * 10)["p99"] is None                  # too few samples to say
    p = percentiles(list(range(1, 101)))
    assert (p["p50"], p["p95"], p["p99"], p["max"], p["n"]) == (50, 95, 99, 100, 100)


def test_publisher_measures_handover_queue_and_publish_on_real_traffic():
    from app.intel.bus import MemoryBus

    async def go():
        pub = _pub(MemoryBus(), intel_bus_local_queue=1000, intel_bus_max_backlog=10_000)
        for i in range(200):
            assert pub.submit("capture", f"k{i}", lambda: {"i": 1})
        m = pub.metrics()
        assert m["queue"]["depth"] == 200 and m["queue"]["oldest_age_ms"] >= 0
        h = m["handover_us"]
        assert h["n"] == 200 and 0 < h["p50"] <= h["p95"] <= h["p99"] <= h["max"]
        await pub.flush()
        m = pub.metrics()
        assert m["queue"] == {"depth": 0, "max": 1000, "oldest_age_ms": 0.0}
        assert m["counters"]["published"] == 200 and m["publish_ms"]["n"] == 200
        assert m["seq"] == {"capture": 200} and m["drops"]["total"] == 0
    asyncio.run(go())


def test_oldest_queued_message_age_grows_while_it_waits():
    from app.intel.bus import MemoryBus

    async def go():
        pub = _pub(MemoryBus())
        pub.submit("capture", "k", lambda: {})
        await asyncio.sleep(0.05)
        assert pub.metrics()["queue"]["oldest_age_ms"] >= 40
    asyncio.run(go())


def test_every_kind_of_drop_is_counted_by_reason():
    from app.intel.bus import MemoryBus

    class Broken(MemoryBus):
        async def xlen(self, stream):
            raise ConnectionError("redis down")

    async def go():
        # local queue overflow
        pub = _pub(MemoryBus(), intel_bus_local_queue=2)
        assert [pub.submit("capture", str(i), lambda: {}) for i in range(5)] == [True, True, False, False, False]
        assert pub.metrics()["drops"]["local_queue_overflow"] == 3
        # stream backlog overflow
        pub = _pub(MemoryBus(), intel_bus_max_backlog=3, intel_bus_local_queue=100)
        for i in range(6):
            pub.submit("capture", str(i), lambda: {})
        await pub.flush()
        assert pub.metrics()["drops"]["stream_backlog_overflow"] == 3
        # publish failures (bus down), then counted for 5 s without trying
        pub = _pub(Broken(), intel_bus_local_queue=100)
        for i in range(4):
            pub.submit("capture", str(i), lambda: {})
        await pub.flush()
        m = pub.metrics()
        assert m["drops"]["publish_failures"] == 4 and m["bus_down"] is True
        # build errors
        pub = _pub(MemoryBus())
        pub.submit("capture", "bad", lambda: 1 / 0)
        await pub.flush()
        m = pub.metrics()
        assert m["drops"]["build_errors"] == 1 and m["drops"]["total"] == 1
        assert m["pending_drops"] == {"capture": 1}                 # reported on the next message (gap row)
    asyncio.run(go())


def test_metrics_are_written_to_redis_with_a_ttl_and_never_raise():
    from app.intel.bus import MemoryBus

    async def go():
        bus = MemoryBus()
        pub = _pub(bus, intel_publisher_metrics_s=5.0)
        pub.submit("capture", "k", lambda: {})
        assert await pub.report_once()
        raw = await bus.get("sirb:intel:publisher:metrics")
        m = json.loads(raw)
        assert m["epoch"] == pub.epoch and m["counters"]["submitted"] == 1
        expires = bus.kv["sirb:intel:publisher:metrics"][1]
        assert 14.0 < expires - time.time() <= 15.0               # three reporting intervals

        class Down(MemoryBus):
            async def set(self, *a, **k):
                raise ConnectionError("down")
        assert await _pub(Down()).report_once() is False
    asyncio.run(go())


def test_scanner_starts_the_metrics_reporter_next_to_the_publisher():
    src = (ROOT / "backend/app/scanner_worker.py").read_text(encoding="utf-8")
    assert "pub.report_forever()" in src and src.index("pub.run_forever()") < src.index("pub.report_forever()")


# ---- the worker reads, stores and judges them ------------------------------------------------------------------
def test_worker_reads_publisher_metrics_with_age_and_recent_drop_share():
    from app.intel.bus import MemoryBus

    async def body(sf):
        bus = MemoryBus()
        pub = _pub(bus, intel_bus_local_queue=10)
        w = worker(S(), bus, sf)
        assert await w.read_publisher() == {"missing": True}       # research on, producer not reporting
        for i in range(10):
            pub.submit("capture", str(i), lambda: {})
        await pub.report_once()
        m = await w.read_publisher()
        assert m["age_s"] < 5 and m["window"]["drop_share"] == 0.0
        for i in range(10):                                         # queue full: 10 more submitted, 10 dropped
            pub.submit("capture", f"x{i}", lambda: {})
        await pub.report_once()
        m = await w.read_publisher()
        assert m["window"]["submitted"] == 10 and m["window"]["dropped"] == 10 and m["window"]["drop_share"] == 1.0
        assert w.status()["publisher"]["counters"]["submitted"] == 20
    run_db(body)


def test_publisher_problems_become_failing_health_checks():
    from app.intel import health

    m = asyncio.run(_collect_with(None, {"missing": True}))
    ev = health.evaluate(m)
    assert ev["checks"]["publisher_metrics_age_s"]["status"] == "FAIL"
    assert ev["research_action"] == "none"                         # alerts only: never throttles anything

    pub = {"age_s": 3.0, "handover_us": {"p99": 9_000.0}, "queue": {"oldest_age_ms": 20_000.0},
           "window": {"drop_share": 0.2}}
    ev = health.evaluate(asyncio.run(_collect_with(None, pub)))
    for k in ("publisher_handover_p99_us", "publisher_queue_oldest_ms", "publisher_drop_share"):
        assert ev["checks"][k]["status"] == "FAIL", k
    assert ev["research_action"] == "none"

    ok = {"age_s": 3.0, "handover_us": {"p99": 40.0}, "queue": {"oldest_age_ms": 0.0}, "window": {"drop_share": 0.0}}
    ev = health.evaluate(asyncio.run(_collect_with(None, ok)))
    assert all(ev["checks"][k]["status"] == "OK" for k in ("publisher_metrics_age_s", "publisher_handover_p99_us",
                                                          "publisher_queue_oldest_ms", "publisher_drop_share"))


async def _collect_with(session, publisher):
    from app.intel import health

    class NoDb:
        bind = None

        async def execute(self, *a, **k):
            raise RuntimeError("no database in this test")

        async def rollback(self):
            pass
    return await health.collect(session or NoDb(), queue={"depth": {}, "publisher": publisher})


def test_sequence_gaps_and_throttling_are_counted_from_the_worker_rows():
    from app.intel import health
    from app.intel.store import dq

    async def body(sf):
        async with sf() as s:
            for _ in range(6):
                dq(s, "transport_gap", provider="capture")
            for _ in range(3):
                dq(s, "research_throttled", provider="research_worker")
            await s.commit()
        async with sf() as s:
            m = await health.collect(s)
        assert m["stream_gaps_1h"] == 6.0 and m["research_throttled_1h"] == 3.0
        ev = health.evaluate(m)
        assert ev["checks"]["stream_gaps_1h"]["status"] == "FAIL"
        assert ev["checks"]["research_throttled_1h"]["status"] == "OK"
    run_db(body)


def test_failing_checks_are_recorded_as_alerts_at_most_once_per_interval(caplog):
    import logging

    from app.intel.bus import MemoryBus
    from app.intel.models import DataQualityEvent

    async def body(sf):
        w = worker(S(intel_pipeline_alert_repeat_s=600), MemoryBus(), sf)
        gates = {"checks": {"publisher_drop_share": {"status": "FAIL", "value": 0.2, "fail": 0.05, "action": "none"},
                            "queue_depth": {"status": "WARN", "value": 600, "fail": 1500, "action": "none"}}}
        with caplog.at_level(logging.WARNING, logger="intel.worker"):
            assert await w.record_alerts(gates) == ["publisher_drop_share"]
            assert await w.record_alerts(gates) == []                 # repeated within the interval: once
        assert await count(sf, DataQualityEvent, DataQualityEvent.kind == "pipeline_alert") == 1
        assert any("research pipeline alert: publisher_drop_share" in r.getMessage() for r in caplog.records)
    run_db(body)


def test_worker_heartbeat_stores_the_publisher_row_for_dashboards_and_the_watchdog():
    from app.intel.bus import MemoryBus
    from app.intel.models import JobCheckpoint

    async def body(sf):
        bus = MemoryBus()
        pub = _pub(bus)
        pub.submit("capture", "k", lambda: {})
        await pub.report_once()
        w = worker(S(), bus, sf)
        await w.beat()                                               # beat 1 writes the database rows
        async with sf() as s:
            row = await s.get(JobCheckpoint, "publisher:scanner")
            wrow = await s.get(JobCheckpoint, "worker:research")
        assert row is not None and row.heartbeat_at is not None
        assert row.state["epoch"] == pub.epoch and "handover_us" in row.state
        assert wrow.state["publisher"]["epoch"] == pub.epoch
        hb = json.loads(await bus.get("sirb:intel:worker:hb:w1"))
        assert hb["publisher"]["counters"]["submitted"] == 1
    run_db(body)


# ---- the dashboard view -----------------------------------------------------------------------------------------
def test_pipeline_view_shows_metrics_and_current_alerts():
    from app.intel.monitoring import pipeline
    from app.intel.store import checkpoint, dq

    async def body(sf):
        s = S()
        async with sf() as db:
            out = await pipeline(db, s)
        assert out["status"] == "FAIL"                                # research on, nothing reporting
        assert {a["check"] for a in out["alerts"]} == {"worker_heartbeat", "publisher_metrics"}

        now = datetime.now(timezone.utc)
        async with sf() as db:
            p = await checkpoint(db, "publisher:scanner")
            p.heartbeat_at, p.state = now, {"age_s": 2.0, "epoch": "e1", "handover_us": {"p50": 3, "p95": 8, "p99": 20},
                                            "queue": {"depth": 0, "oldest_age_ms": 0.0},
                                            "drops": {"total": 0}, "window": {"drop_share": 0.0}}
            w = await checkpoint(db, "worker:research")
            w.heartbeat_at, w.state = now, {"backlog": {"capture": 3}, "oldest_age_s": 1.5, "throttled": None,
                                            "streams": {"capture": {"processed": 10, "gaps": 1, "lost_messages": 2}},
                                            "health_gates": {"status": "OK", "checks": {}}}
            dq(db, "transport_gap", provider="capture")
            dq(db, "pipeline_alert", provider="publisher_drop_share", detail={"value": 0.2, "fail": 0.05})
            await db.commit()
        async with sf() as db:
            out = await pipeline(db, s)
        assert out["status"] == "OK" and out["alerts"] == []
        assert out["publisher"]["handover_us"]["p99"] == 20 and out["worker"]["backlog"] == {"capture": 3}
        assert out["streams"]["capture"]["gaps"] == 1 and out["last_24h"]["transport_gap"] == 1
        assert out["alert_log"][0]["check"] == "publisher_drop_share"

        async with sf() as db:
            p = await checkpoint(db, "publisher:scanner")
            p.heartbeat_at = now - timedelta(minutes=30)
            await db.commit()
        async with sf() as db:
            out = await pipeline(db, s)
        assert out["status"] == "FAIL" and [a["check"] for a in out["alerts"]] == ["publisher_metrics"]

        off = S(intel_capture_enabled=False, intel_discovery_enabled=False)
        async with sf() as db:
            assert (await pipeline(db, off))["status"] in ("OFF", "OK")
    run_db(body)


def test_pipeline_endpoint_is_admin_only():
    from app.api.research import router

    route = next(r for r in router.routes if getattr(r, "path", "") == "/api/research/pipeline")
    assert route is not None
    assert any("check_password" in repr(d.dependency) for d in router.dependencies)


# ---- host watchdog -----------------------------------------------------------------------------------------------
def _watchdog():
    spec = importlib.util.spec_from_file_location("watchdog_t", ROOT / "deploy/monitor/watchdog.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_watchdog_research_checks():
    wd = _watchdog()
    now = datetime.now(timezone.utc)
    fresh, old = now.isoformat(), (now - timedelta(minutes=30)).isoformat()
    assert wd.research_problems({}, []) == {}                       # research not deployed: silent
    assert wd.research_problems({"worker:research": fresh, "publisher:scanner": fresh}, []) == {}
    assert "research:worker" in wd.research_problems({"worker:research": old, "publisher:scanner": fresh}, [])
    bad = wd.research_problems({"worker:research": fresh, "publisher:scanner": old}, [["publisher_drop_share", "2"]])
    assert set(bad) == {"research:publisher", "research:publisher_drop_share"}
    assert "stopped reporting" in bad["research:publisher"]
