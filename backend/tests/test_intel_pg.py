"""PostgreSQL and Redis integration tests for the intel tables (Phase 1-8).

They run only when a real server is given (CI starts PostgreSQL 16 and Redis 7 service containers):
  TEST_PG_URL     postgresql+asyncpg://user:pass@host:5432/db   (the database is wiped: use a throw-away one)
  TEST_REDIS_URL  redis://host:6379/15
Covered: INSERT ... ON CONFLICT DO NOTHING, concurrent writers, transactions, row locking (SKIP LOCKED) and the
lease, exact NUMERIC precision, additive migration of a populated pre-V2 database, retention, capture and the
Smart Money engine on PostgreSQL, Redis-shared budgets.
"""

from __future__ import annotations

import asyncio
import os
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, inspect, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Base
from tests.intel_helpers import T0

PG = os.environ.get("TEST_PG_URL")
REDIS = os.environ.get("TEST_REDIS_URL")
pg = pytest.mark.skipif(not PG, reason="TEST_PG_URL not set (runs in CI with a PostgreSQL service)")
rd = pytest.mark.skipif(not REDIS, reason="TEST_REDIS_URL not set (runs in CI with a Redis service)")


def run_pg(body, *, schema_only: bool = False):
    async def go():
        eng = create_async_engine(PG, pool_size=10, max_overflow=10)
        async with eng.begin() as c:
            await c.run_sync(Base.metadata.drop_all)
            if not schema_only:
                await c.run_sync(Base.metadata.create_all)
        try:
            return await body(eng, async_sessionmaker(eng, expire_on_commit=False))
        finally:
            await eng.dispose()
    return asyncio.run(go())


def tx_rows(n, start=0):
    from app.intel.sm.reconstruct import Leg, WalletTx, classify, movement_rows

    rows = []
    for i in range(start, start + n):
        rows += movement_rows(classify(WalletTx(
            chain="solana", wallet=f"W{i % 7}", tx_hash=f"sig{i}", block_time=T0 + timedelta(seconds=i),
            detected_at=T0 + timedelta(seconds=i + 2), fee_raw=5000, native_raw=-10**9,
            legs=[Leg(f"T{i % 13}", 10**6 + i, 6)], native_usd=Decimal("101.25"))))
    return rows


@pg
def test_pg_insert_ignore_is_idempotent_and_counts_new_rows():
    async def body(eng, sf):
        from app.intel.sm.models import SmWalletTx
        from app.intel.store import insert_ignore

        async with sf() as s:
            a = await insert_ignore(s, SmWalletTx, tx_rows(1200), ["tx_key"])     # > one 500-row chunk
            b = await insert_ignore(s, SmWalletTx, tx_rows(1300), ["tx_key"])
            await s.commit()
            n = (await s.execute(select(func.count()).select_from(SmWalletTx))).scalar()
        return a, b, n
    assert run_pg(body) == (1200, 100, 1300)


@pg
def test_pg_concurrent_writers_never_duplicate_or_fail():
    async def body(eng, sf):
        from app.intel.sm.models import SmRegistryEvent, SmWallet, SmWalletTx
        from app.intel.sm.registry import ensure_wallet
        from app.intel.store import insert_ignore

        async def writer(k):
            async with sf() as s:
                n = await insert_ignore(s, SmWalletTx, tx_rows(300, start=k * 100), ["tx_key"])
                await ensure_wallet(s, "solana", "SameWallet", source=f"w{k}", observed_at=T0)
                await s.commit()
                return n
        got = await asyncio.gather(*(writer(k) for k in range(8)))
        async with sf() as s:
            rows = (await s.execute(select(func.count()).select_from(SmWalletTx))).scalar()
            ws = (await s.execute(select(func.count()).select_from(SmWallet))).scalar()
            evs = (await s.execute(select(func.count()).select_from(SmRegistryEvent))).scalar()
        return sum(got), rows, ws, evs
    inserted, rows, ws, evs = run_pg(body)
    assert rows == 1000 and inserted == 1000          # ranges overlap; each row written exactly once
    assert ws == 1 and evs == 1


@pg
def test_pg_transaction_rollback_and_savepoint():
    async def body(eng, sf):
        from app.intel.sm.models import SmEdge
        from app.intel.sm.graph import Edge

        e = Edge("solana", "A", "B", "funding", 0.7, T0, T0, "test", {"tx": "x"})
        async with sf() as s:
            s.add(SmEdge(**e.row()))
            await s.flush()
            await s.rollback()
        async with sf() as s:
            async with s.begin():
                s.add(SmEdge(**e.row()))
                try:
                    async with s.begin_nested():
                        s.add(SmEdge(**e.row()))                  # duplicate key inside a savepoint
                        await s.flush()
                except Exception:
                    pass
        async with sf() as s:
            return (await s.execute(select(func.count()).select_from(SmEdge))).scalar()
    assert run_pg(body) == 1


@pg
def test_pg_row_locking_and_lease():
    async def body(eng, sf):
        from app.intel.models import JobCheckpoint
        from app.intel.store import acquire_lease, release_lease

        async with sf() as s:
            s.add(JobCheckpoint(job="lockme"))
            await s.commit()
        a, b = sf(), sf()
        await a.begin()
        await b.begin()
        first = (await a.execute(select(JobCheckpoint).where(JobCheckpoint.job == "lockme")
                                 .with_for_update(skip_locked=True))).scalar_one_or_none()
        second = (await b.execute(select(JobCheckpoint).where(JobCheckpoint.job == "lockme")
                                  .with_for_update(skip_locked=True))).scalar_one_or_none()
        await a.rollback()
        await b.rollback()
        await a.close()
        await b.close()

        async def grab(k):
            async with sf() as s:
                ok = await acquire_lease(s, "sm:engine:lease", f"owner{k}", 60, now=T0)
                await s.commit()
                return ok
        wins = await asyncio.gather(*(grab(k) for k in range(8)))
        async with sf() as s:
            row = await s.get(JobCheckpoint, "sm:engine:lease")
            holder = row.lease_owner
            await release_lease(s, "sm:engine:lease", holder)
            await s.commit()
        async with sf() as s:
            again = await acquire_lease(s, "sm:engine:lease", "late", 60, now=T0)
        return first is not None, second is None, sum(wins), again
    locked, skipped, winners, again = run_pg(body)
    assert locked and skipped and winners == 1 and again


@pg
def test_pg_numeric_precision_is_exact():
    async def body(eng, sf):
        from app.intel.models import PriceObservation
        from app.intel.sm.models import SmWalletTx

        tiny = Decimal("0.000000000000000001")
        big = Decimal("12345678901234567890.123456789012345678")
        u256 = Decimal(2**256 - 1)
        async with sf() as s:
            s.add(PriceObservation(chain="solana", token_address="T", ts=T0, price_usd=tiny, source="a"))
            s.add(PriceObservation(chain="solana", token_address="T", ts=T0 + timedelta(seconds=1), price_usd=big,
                                   source="a"))
            s.add(SmWalletTx(tx_key="k", chain="solana", wallet="W", tx_hash="h", kind="buy", raw_amount=u256,
                             quote_usd=Decimal("0.12345678"), detected_at=T0, source="t"))
            await s.commit()
        async with sf() as s:
            px = [p for (p,) in (await s.execute(select(PriceObservation.price_usd).order_by(PriceObservation.ts)))]
            raw, q = (await s.execute(select(SmWalletTx.raw_amount, SmWalletTx.quote_usd))).one()
            col = (await s.execute(text("select data_type, numeric_precision, numeric_scale from "
                                        "information_schema.columns where table_name='intel_sm_wallet_txs' "
                                        "and column_name='raw_amount'"))).one()
        return px, raw, q, col, tiny, big, u256
    px, raw, q, col, tiny, big, u256 = run_pg(body)
    assert px == [tiny, big] and raw == u256 and q == Decimal("0.12345678")
    assert col[0] == "numeric" and col[1] == 78 and col[2] == 0


@pg
def test_pg_additive_migration_on_a_populated_pre_v2_database():
    async def body(eng, sf):
        from app.db import _add_missing_columns
        from app.models import Badge, Chain, Signal, SmartWallet, Token, WalletSource, WalletTrade

        old = [t for t in Base.metadata.sorted_tables if not t.name.startswith("intel_")]
        async with eng.begin() as c:
            await c.run_sync(lambda conn: Base.metadata.create_all(conn, tables=old))
            # an older Phase-2 checkpoint table without the lease columns
            await c.execute(text("create table intel_job_checkpoints (job varchar(64) primary key, cursor "
                                 "varchar(200), state json, requests_used integer, status varchar(16), "
                                 "heartbeat_at timestamptz, updated_at timestamptz not null default now())"))
        async with sf() as s:
            tok = Token(chain=Chain.solana, address="Mint1", symbol="M")
            s.add(tok)
            await s.flush()
            s.add(Signal(token_id=tok.id, score=80, badge=list(Badge)[0], price_usd=1.0, payload={}))
            s.add(SmartWallet(chain=Chain.solana, address="W1", source=WalletSource.manual))
            s.add(WalletTrade(chain=Chain.solana, wallet="W1", token_address="Mint1", tx_hash="h", amount=1.0))
            await s.execute(text("insert into intel_job_checkpoints (job, status) values ('old', 'idle')"))
            await s.commit()
        async with eng.begin() as c:                      # what init_db() does on deploy
            await c.run_sync(Base.metadata.create_all)
            await c.run_sync(_add_missing_columns)
        async with eng.connect() as c:
            names = await c.run_sync(lambda conn: set(inspect(conn).get_table_names()))
            cols = await c.run_sync(lambda conn: {x["name"] for x in inspect(conn).get_columns("intel_job_checkpoints")})
        async with sf() as s:
            kept = [(await s.execute(select(func.count()).select_from(m))).scalar()
                    for m in (Token, Signal, SmartWallet, WalletTrade)]
            old_job = (await s.execute(text("select status from intel_job_checkpoints where job='old'"))).scalar()
        return names, cols, kept, old_job
    names, cols, kept, old_job = run_pg(body, schema_only=True)
    assert {"intel_sm_wallets", "intel_sm_registry_events", "intel_sm_wallet_txs", "intel_sm_edges",
            "intel_feature_snapshots", "intel_signal_events"} <= names
    assert {"lease_owner", "lease_until"} <= cols and kept == [1, 1, 1, 1] and old_job == "idle"


@pg
def test_pg_retention_keeps_referenced_rows():
    async def body(eng, sf):
        from types import SimpleNamespace

        from app.intel.models import FeatureSnapshot, PriceObservation, SignalEvent
        from app.intel.retention import apply_retention
        from app.intel.sm.models import SmEdge, SmRegistryEvent, SmWalletTx
        from app.intel.sm.registry import event_row

        now = T0 + timedelta(days=400)
        async with sf() as s:
            for i, age in enumerate((300, 10)):
                t = now - timedelta(days=age)
                s.add(FeatureSnapshot(snapshot_key=f"f{i}", chain="solana", token_address=f"T{i}",
                                      feature_schema_version="v", features={}, provenance={}, content_hash="h",
                                      observed_at=t, available_at=t))
                s.add(PriceObservation(chain="solana", token_address=f"T{i}", ts=t, price_usd=Decimal(1), source="d"))
                s.add(SmWalletTx(tx_key=f"x{i}", chain="solana", wallet="W", tx_hash=f"h{i}", kind="buy",
                                 detected_at=t, block_time=t, source="t"))
                s.add(SmEdge(edge_key=f"e{i}", chain="solana", src="A", dst="B", kind="funding", confidence=.7,
                             available_at=t, source="t"))
                s.add(SmRegistryEvent(**event_row("solana", f"W{i}", None, "DISCOVERED", t, source="t", reason="r")))
            await s.flush()
            old_snap = (await s.execute(select(FeatureSnapshot.id).where(FeatureSnapshot.token_address == "T0"))).scalar()
            s.add(SignalEvent(event_key="ev", strategy_id="v1_baseline", strategy_version="1", mode="production_v1",
                              decision="signalled", state="TRACKING", chain="solana", token_address="T0",
                              signal_time=now - timedelta(days=300), feature_snapshot_id=old_snap))
            await s.commit()
        st = SimpleNamespace(intel_retention_days=90, intel_retention_signal_days=365, intel_sm_retention_days=180)
        async with sf() as s:
            out = await apply_retention(s, st, now)
            await s.commit()
            left = {m.__name__: (await s.execute(select(func.count()).select_from(m))).scalar()
                    for m in (FeatureSnapshot, PriceObservation, SmWalletTx, SmEdge, SmRegistryEvent)}
        return out, left
    out, left = run_pg(body)
    assert left["FeatureSnapshot"] == 2 and left["PriceObservation"] == 2       # referenced by a kept signal
    assert left["SmWalletTx"] == 1 and left["SmEdge"] == 1 and left["SmRegistryEvent"] == 2   # history kept
    assert out["sm_wallet_txs"] == 1


@pg
def test_pg_capture_and_smart_money_engine():
    async def body(eng, sf):
        from app.config import get_settings
        from app.intel.capture import write_capture
        from app.intel.sm.engine import SmartMoneyEngine
        from app.intel.sm.models import SmTokenScore, SmWalletEntry, SmWalletTx
        from tests.test_intel_capture import _cycle
        from tests.test_sm_engine import seed

        async with sf() as s:
            a = await write_capture(s, _cycle(), research_min_score=0, negative_rate=0.0)
            b = await write_capture(s, _cycle(), research_min_score=0, negative_rate=0.0)
            await s.commit()
        await seed(sf)
        st = get_settings().model_copy(update={"intel_sm_enabled": True, "intel_sm_discovery_token_rate": 1.0})
        eng = SmartMoneyEngine(st, sf)
        r1 = await eng.run_once(T0 + timedelta(days=3))
        r2 = await eng.run_once(T0 + timedelta(days=3, hours=1))
        async with sf() as s:
            n = [(await s.execute(select(func.count()).select_from(m))).scalar()
                 for m in (SmWalletTx, SmWalletEntry, SmTokenScore)]
        return a, b, r1, r2, n
    a, b, r1, r2, n = run_pg(body)
    assert b.get("events", 0) == 0 and a.get("events", 0) > 0
    for r in (r1, r2):
        assert not [k for k, v in r.items() if isinstance(v, dict) and "error" in v], r
    assert n[0] == 24 and n[1] == 12 and n[2] >= 12        # seeded snapshots + the capture's


@rd
def test_redis_shared_budget_is_shared_between_processes():
    from app.cache import Cache
    from app.intel.sm.providers import SharedBudget

    async def go():
        c1, c2 = Cache(REDIS), Cache(REDIS)
        assert c1.backend == "redis"
        clock = lambda: 7_000_000.0 + (os.getpid() % 1000) * 60      # noqa: E731 - a window of our own
        b1 = SharedBudget(c1, "itest", per_minute=6, reserve=2, clock=clock)
        b2 = SharedBudget(c2, "itest", per_minute=6, reserve=2, clock=clock)
        got = [await b1.try_take(), await b2.try_take(), await b1.try_take(), await b2.try_take(),
               await b1.try_take(), await b2.try_take("scanner"), await b1.try_take("scanner"),
               await b2.try_take("scanner")]
        used = await b1.used()
        await c1.close()
        await c2.close()
        return got, used
    got, used = asyncio.run(go())
    # research stops at 4 (6 - reserve 2) in the window both processes share; the scanner gets the reserve
    assert got == [True, True, True, True, False, True, True, False] and used == 6


@rd
def test_redis_gecko_budget_window():
    from app.cache import Cache
    from app.gecko_budget import API_SHARE, GeckoBudget

    async def go():
        c = Cache(REDIS)
        await c._redis.flushdb()
        g = GeckoBudget(c)
        ok = [await g.try_take() for _ in range(API_SHARE + 3)]
        await g.block()
        blocked = await g.try_take()
        await c.close()
        return ok, blocked
    ok, blocked = asyncio.run(go())
    assert sum(ok) == API_SHARE and blocked is False


@pg
def test_pg_research_pool_is_bounded_limited_and_cannot_starve_the_scanner_pool():
    """The research engine has its own fixed pool with server-side limits; when research holds every research
    connection, more research waits and times out while the scanner's pool still answers at once."""
    async def go():
        from app.config import get_settings
        from app.intel.db import research_engine

        st = get_settings().model_copy(update={"intel_db_pool_size": 2, "intel_db_pool_timeout_s": 0.5,
                                               "intel_db_statement_timeout_ms": 300})
        reng = research_engine(st, PG)
        seng = create_async_engine(PG)
        try:
            async with reng.connect() as c:
                limits = {k: (await c.execute(text(f"show {k}"))).scalar()
                          for k in ("statement_timeout", "lock_timeout", "idle_in_transaction_session_timeout",
                                    "application_name")}
                cancelled = False
                try:
                    await c.execute(text("select pg_sleep(2)"))
                except Exception as e:      # QueryCanceledError: statement timeout
                    cancelled = "timeout" in str(e).lower() or "cancel" in str(e).lower()
            held = [await reng.connect() for _ in range(2)]
            t = asyncio.get_running_loop().time()
            exhausted = False
            try:
                async with reng.connect():
                    pass
            except Exception:
                exhausted = True
            waited = asyncio.get_running_loop().time() - t
            async with seng.connect() as c:                       # scanner pool unaffected
                ok = (await c.execute(text("select 1"))).scalar() == 1
            for h in held:
                await h.close()
            return limits, cancelled, exhausted, waited, ok
        finally:
            await reng.dispose()
            await seng.dispose()
    limits, cancelled, exhausted, waited, ok = asyncio.run(go())
    assert limits["statement_timeout"] == "300ms" and limits["application_name"] == "sirb-intel"
    assert limits["lock_timeout"] == "2s" and limits["idle_in_transaction_session_timeout"] == "1min"
    assert cancelled                                      # a slow research statement is cancelled
    assert exhausted and waited < 2.0                     # no overflow connections for research
    assert ok


@pg
def test_pg_research_batches_commit_so_scanner_writes_never_wait_for_a_whole_step():
    """While the SM engine runs on the research pool, a scanner-pool write to a table the engine also reads
    commits promptly (each research batch is its own short transaction)."""
    async def body(eng, sf):
        from app.config import get_settings
        from app.intel.db import research_engine
        from app.intel.sm.engine import SmartMoneyEngine
        from app.models import SmartWallet
        from tests.test_sm_engine import seed

        await seed(sf, n=40)
        st = get_settings().model_copy(update={"intel_sm_enabled": True, "intel_batch_rows": 20})
        reng = research_engine(st, PG)
        rsf = async_sessionmaker(reng, expire_on_commit=False)
        lat = []

        async def scanner_writes():
            for i in range(30):
                t = asyncio.get_running_loop().time()
                async with sf() as s:
                    w = (await s.execute(select(SmartWallet).limit(1))).scalar_one()
                    w.label = f"n{i}"
                    await s.commit()
                lat.append(asyncio.get_running_loop().time() - t)
                await asyncio.sleep(0.01)
        try:
            r, _ = await asyncio.gather(SmartMoneyEngine(st, rsf).run_once(T0 + timedelta(days=6)),
                                        scanner_writes())
        finally:
            await reng.dispose()
        return r, max(lat)
    r, worst = run_pg(body)
    assert not [k for k, v in r.items() if isinstance(v, dict) and "error" in v], r
    assert worst < 1.0, worst


@pg
def test_pg_early_discovery_engine_and_exact_tick_units():
    """Phase 5/6 on PostgreSQL: the engine pass (JSON, RETURNING, the lease) and exact u64 amounts in NUMERIC."""
    from tests.test_early_discovery import check_engine_pass, engine_pass

    async def body(eng, sf):
        res = await engine_pass(sf)
        from app.intel.early.models import EdTick
        from app.intel.early.normalize import Tk
        from app.intel.store import insert_ignore

        big = 2 ** 64 - 1
        async with sf() as s:
            t = Tk("solana", "MintBig", "swap", T0, "receipt", "pumpportal", Decimal("0.000000123456789012345678"),
                   side=1, wallet="w", tx="tbig", token_raw=big, quote_raw=big - 1, liquidity_native_raw=big)
            await insert_ignore(s, EdTick, [t.row(Decimal("187.123456789"))], ["tick_key"])
            await s.commit()
            row = (await s.execute(select(EdTick).where(EdTick.tx == "tbig"))).scalar_one()
        return res, row
    res, row = run_pg(body)
    check_engine_pass(res)
    assert int(row.token_raw) == 2 ** 64 - 1 and int(row.quote_raw) == 2 ** 64 - 2
    assert row.price_native == Decimal("0.000000123456789012345678")


@rd
def test_redis_early_block_time_lookups_share_the_research_budget():
    from app.cache import Cache
    from app.config import get_settings
    from app.intel.early.engine import EarlyEngine

    async def go():
        c = Cache(REDIS)
        await c._redis.flushdb()
        st = get_settings().model_copy(update={"intel_sm_rpc_per_minute": 5, "intel_sm_rpc_scanner_reserve": 2})
        e1, e2 = EarlyEngine(st, None, cache=c), EarlyEngine(st, None, cache=c)
        e1.budget_clock = e2.budget_clock = lambda: 8_000_000.0 + (os.getpid() % 1000) * 60   # a window of our own
        got = [await e1._take(), await e2._take(), await e1._take(), await e2._take()]
        await c.close()
        return got
    # research may take 5 - 2 = 3 slots per minute, across engines; the scanner keeps the reserve
    assert asyncio.run(go()) == [True, True, True, False]


# ---- Phase 7: research worker over real Redis Streams and PostgreSQL ---------------------------------------------
@rd
def test_redis_bus_ack_recovery_claim_retry_dead_letter_and_bounds():
    from app.intel.bus import GROUP, Message, RedisBus
    from tests.test_research_worker import S

    async def go():
        bus = RedisBus(REDIS)
        pre = f"t{os.getpid()}"
        st = S(intel_bus_prefix=pre, intel_bus_max_retries=2, intel_bus_claim_idle_ms=0, intel_bus_max_backlog=3)
        await bus.delete(f"{pre}:capture", f"{pre}:dlq")
        from app.intel.bus import Consumer, Publisher

        pub = Publisher(bus, st)
        for i in range(5):
            pub.submit("capture", f"k{i}", lambda i=i: {"i": i})
        await pub.flush()
        assert await bus.xlen(f"{pre}:capture") == 3 and pub.stats["dropped_backlog"] == 2
        seen: list[int] = []

        async def ok(m):
            seen.append(m.body["i"])
        # consumer "dead" reads everything and never acknowledges
        await bus.ensure_group(f"{pre}:capture", GROUP)
        assert len(await bus.read_new(f"{pre}:capture", GROUP, "dead", 10)) == 3
        assert await bus.pending_count(f"{pre}:capture", GROUP) == 3
        c = Consumer(bus, st, "capture", ok, consumer="alive")
        await c.poll(block_ms=0)
        assert sorted(seen) == [0, 1, 2] and c.stats["claimed"] == 3
        assert await bus.xlen(f"{pre}:capture") == 0 and await bus.pending_count(f"{pre}:capture", GROUP) == 0
        # a message that always fails: retried, then dead-lettered
        await bus.add(f"{pre}:capture", Message("capture", "bad", {"i": 9}, epoch="x", seq=1).fields())

        async def boom(m):
            raise RuntimeError("nope")
        c2 = Consumer(bus, st, "capture", boom, consumer="alive2")
        for _ in range(5):
            c2._last_claim = 0
            await c2.poll(block_ms=0)
        assert c2.stats["dead_lettered"] == 1
        assert await bus.xlen(f"{pre}:capture") == 0 and await bus.xlen(f"{pre}:dlq") == 1
        await bus.delete(f"{pre}:capture", f"{pre}:dlq")
        await bus.close()
    asyncio.run(go())


@pg
@rd
def test_pg_redis_worker_end_to_end_with_restart():
    from app.intel.bus import GROUP, Publisher, RedisBus
    from app.intel.capture import RemoteCapture
    from app.intel.models import CandidateObservation, FeatureSnapshot
    from app.intel.worker import ResearchWorker
    from tests.test_research_worker import S, cycle

    async def body(eng, sf):
        bus = RedisBus(REDIS)
        pre = f"e{os.getpid()}"
        await bus.delete(f"{pre}:capture", f"{pre}:tap", f"{pre}:dlq")
        st = S(intel_bus_prefix=pre, intel_bus_claim_idle_ms=3_600_000)
        pub = Publisher(bus, st)
        rc = RemoteCapture(st, pub)
        for k in range(3):
            rc.submit(cycle(cycle_id=f"2026-11-01T12:0{k}:00+00:00"))
        await pub.flush()
        await bus.ensure_group(f"{pre}:capture", GROUP)
        await bus.read_new(f"{pre}:capture", GROUP, "w1", 1)           # w1 takes one and crashes
        w = ResearchWorker(st, bus, sf, consumer="w1", jobs=[])
        for _ in range(3):
            await w.consume_once(block_ms=0)
        async with sf() as s:
            n_obs = (await s.execute(select(func.count()).select_from(CandidateObservation))).scalar()
            n_snap = (await s.execute(select(func.count()).select_from(FeatureSnapshot))).scalar()
        assert w.consumers["capture"].stats["recovered"] == 1 and w.consumers["capture"].stats["processed"] == 3
        assert n_obs == 9 and n_snap >= 3
        assert await bus.xlen(f"{pre}:capture") == 0
        await bus.delete(f"{pre}:capture", f"{pre}:tap", f"{pre}:dlq")
        await bus.close()
    run_pg(body)


@pg
def test_pg_research_role_is_least_privilege():
    from pathlib import Path

    from sqlalchemy.engine import make_url

    script = (Path(__file__).resolve().parents[2] / "deploy/postgres/intel_role.sql").read_text(encoding="utf-8")
    script = script.replace(":intel_password", "'intel-test-pw'")

    async def body(eng, sf):
        async with eng.connect() as c:
            raw = await c.get_raw_connection()
            await raw.driver_connection.execute(script)
            await raw.driver_connection.execute(script)             # idempotent
        url = make_url(PG).set(username="sirb_intel", password="intel-test-pw")
        e2 = create_async_engine(url)
        denied, allowed = [], []
        try:
            for q in ("SELECT count(*) FROM users", "SELECT count(*) FROM withdrawals",
                      "SELECT count(*) FROM user_sessions", "SELECT key_enc FROM trading_accounts",
                      "SELECT * FROM trading_accounts", "INSERT INTO signals (id) VALUES (999999)",
                      "UPDATE live_positions SET id = id", "DELETE FROM paper_positions", "UPDATE price_orders SET id = id",
                      "DELETE FROM withdraw_addresses", "UPDATE signals SET id = id",
                      "DROP TABLE intel_signal_events", "CREATE TABLE x_evil (id int)"):
                try:
                    async with e2.begin() as c:
                        await c.execute(text(q))
                    allowed.append(q)
                except Exception:
                    denied.append(q)
            async with e2.begin() as c:
                await c.execute(text("SELECT pubkey FROM trading_accounts"))
                await c.execute(text("SELECT count(*) FROM tokens"))
                await c.execute(text("SELECT count(*) FROM wallet_trades"))
                await c.execute(text("SELECT count(*) FROM intel_av2_evaluations"))
                await c.execute(text("UPDATE intel_av2_signals SET status = status WHERE false"))
                await c.execute(text("INSERT INTO intel_data_quality_events (kind, count, observed_at) "
                                     "VALUES ('role_test', 1, now())"))
                await c.execute(text("DELETE FROM intel_data_quality_events WHERE kind = 'role_test'"))
                tmo = (await c.execute(text("SHOW statement_timeout"))).scalar()
        finally:
            await e2.dispose()
        return denied, allowed, tmo
    denied, allowed, tmo = run_pg(body)
    assert allowed == [], allowed
    assert len(denied) == 13 and tmo == "15s"


# ---- Phase 8: Alpha V2 on PostgreSQL 16 / Redis 7 -----------------------------------------------------------------
@pg
def test_pg_alpha_v2_schema_and_numeric_precision():
    async def body(eng, sf):
        from app.intel.alpha.models import Av2Evaluation

        async with eng.connect() as c:
            tables = set(await c.run_sync(lambda sc: inspect(sc).get_table_names()))
            cols = {x["name"]: x for x in await c.run_sync(
                lambda sc: inspect(sc).get_columns("intel_av2_evaluations"))}
        tiny = Decimal("0.0000000123456789012345678901")
        async with sf() as s:
            s.add(Av2Evaluation(eval_key="k1", chain="solana", token_address="T", as_of=T0, available_at=T0,
                                config_id="c", config_hash="h", versions={}, decision="WATCH", phase="UNKNOWN",
                                price_usd=tiny, liquidity_usd=Decimal("123456.12345678"), inputs={},
                                inputs_hash="x", features={}, components={}, gates={}, ablations={},
                                reason_codes=[], explanation={}))
            await s.commit()
            got = (await s.execute(select(Av2Evaluation.price_usd, Av2Evaluation.liquidity_usd))).one()
        return tables, cols, got, tiny
    tables, cols, got, tiny = run_pg(body)
    assert {"intel_av2_configs", "intel_av2_evaluations", "intel_av2_signals", "intel_av2_transitions",
            "intel_av2_phase_transitions", "intel_av2_regimes"} <= tables
    assert "NUMERIC(60, 40)" in str(cols["price_usd"]["type"]).upper()
    assert got[0] == tiny and got[1] == Decimal("123456.12345678")


@pg
def test_pg_alpha_v2_engine_idempotent_concurrent_and_reproducible():
    from app.intel.alpha import engine as AE
    from app.intel.alpha.models import Av2Config, Av2Evaluation, Av2Regime
    from app.intel.models import SignalEvent
    from tests.test_alpha_v2_engine import TOK, seed, settings

    async def body(eng, sf):
        await seed(sf)
        st = settings()
        a, b = AE.AlphaEngine(st, sf), AE.AlphaEngine(st, sf)
        await asyncio.gather(a.run_once(now=T0), b.run_once(now=T0))          # one lease, no duplicates
        await AE.AlphaEngine(st, sf).run_once(now=T0 + timedelta(seconds=60))  # restarted worker, same bucket
        from app.intel.alpha import evaluate as EV

        async with sf() as s:
            n = (await s.execute(select(func.count()).select_from(Av2Evaluation))).scalar()
            n_rg = (await s.execute(select(func.count()).select_from(Av2Regime))).scalar()
            n_ev = (await s.execute(select(func.count()).select_from(SignalEvent).where(
                SignalEvent.strategy_id == "shadow:alpha_v2"))).scalar()
            rows = (await s.execute(select(Av2Evaluation))).scalars().all()
            same = []
            for r in rows:
                cfg = (await s.execute(select(Av2Config).where(Av2Config.config_hash == r.config_hash))).scalar_one()
                ctx, cnt = AE.restore_ctx(r.inputs)
                ev = EV.evaluate(ctx, {"id": cfg.config_id, "hash": cfg.config_hash, "body": cfg.body},
                                 ctx_counts=cnt)
                same.append(ev["decision"] == r.decision and ev["reason_codes"] == r.reason_codes)
            good = next(r for r in rows if r.token_address == TOK)
        return n, n_rg, n_ev, same, good
    n, n_rg, n_ev, same, good = run_pg(body)
    assert n == 2 and n_rg == 1 and n_ev == 2 and all(same)
    # discovery sources came from the JSON column without an aggregate over JSON (PostgreSQL has no max(json))
    assert good.inputs["ctx"]["discovery_sources"] == ["dex_boost_latest"]
    assert isinstance(good.price_usd, Decimal)


@pg
@rd
def test_pg_redis_alpha_v2_job_in_the_worker_pauses_and_resumes():
    from app.intel.alpha import engine as AE
    from app.intel.alpha.models import Av2Evaluation
    from app.intel.bus import RedisBus
    from app.intel.worker import Job, ResearchWorker
    from tests.test_alpha_v2_engine import seed, settings

    async def body(eng, sf):
        bus = RedisBus(REDIS)
        pre = f"a{os.getpid()}"
        st = settings(intel_bus_prefix=pre, redis_url=REDIS)
        e = AE.from_settings(st, sf)
        w = ResearchWorker(st, bus, sf, consumer="a1", jobs=[Job("alpha_v2", lambda: True, 300.0,
                                                                  lambda: e.run_once(now=T0))])
        await seed(sf)
        await bus.set(f"{pre}:control", b"paused", ttl_s=60)
        paused = await w.run_jobs_once(now=10**9)
        await bus.delete(f"{pre}:control")
        ran = await w.run_jobs_once(now=10**9)
        async with sf() as s:
            n = (await s.execute(select(func.count()).select_from(Av2Evaluation))).scalar()
        await bus.close()
        return paused, ran, n
    paused, ran, n = run_pg(body)
    assert paused == [] and ran == ["alpha_v2"] and n == 2


@rd
def test_redis_entry_trimmed_while_pending_is_reported_and_a_db_outage_is_not_dead_lettered():
    """Real Redis 7: XAUTOCLAIM reports pending entries that MAXLEN deleted; the consumer counts them as lost.
    A transient handler failure is not a delivery that counts toward the dead-letter limit."""
    import asyncio

    from app.config import Settings
    from app.intel.bus import GROUP, Consumer, Message, RedisBus

    async def go():
        bus = RedisBus(REDIS)
        st = f"trim{os.getpid()}:capture"
        await bus.delete(st, f"{st}:transient:x")
        s = Settings(_env_file=None).model_copy(update={"intel_bus_max_retries": 2, "intel_bus_claim_idle_ms": 0})
        for i in (1, 2):
            await bus.add(st, Message("capture", f"k{i}", {"n": i}, epoch="e", seq=i).fields())
        await bus.ensure_group(st, GROUP)
        await bus.read_new(st, GROUP, "dead", 10)            # both delivered to a consumer that died
        assert await bus.oldest_ms(st) is not None and await bus.oldest_ms(st + ":none") is None
        await bus.r.xtrim(st, maxlen=1, approximate=False)   # the older one is trimmed while pending
        calls = {"n": 0}

        async def handler(m):
            calls["n"] += 1
            if calls["n"] <= 4:
                raise ConnectionRefusedError("database down")

        gaps = []

        async def on_gap(kind, detail):
            gaps.append(detail)

        c = Consumer(bus, s, "capture", handler, consumer="alive", on_gap=on_gap)
        c.stream = st
        for _ in range(6):
            c.outage_until = 0
            c._last_claim = -1e9
            await c.poll(block_ms=0)
        try:
            assert c.stats["lost_messages"] == 1 and any(g.get("trimmed_while_pending") for g in gaps)
            assert c.stats["dead_lettered"] == 0 and c.stats["transient_failures"] == 4
            assert c.stats["processed"] == 1 and await bus.pending_count(st, GROUP) == 0
        finally:
            await bus.delete(st)
            await bus.close()

    asyncio.run(go())
