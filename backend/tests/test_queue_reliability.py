"""Queue reliability (Phase 9). Transport is at-least-once (Redis Streams); observable database effects are exactly
once because every handler write is idempotent. These tests drive the consumer through the failure modes:
crash before commit, crash after commit but before the acknowledgement, duplicates, restart, reclaim, Redis
restart, database outage (which must never turn good messages into dead letters), poison messages, partial batch
failures and out-of-order delivery."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from app.config import Settings
from app.intel.bus import GROUP, Consumer, MemoryBus, Message, is_transient
from datetime import timedelta
from decimal import Decimal

from app.intel.early.models import EdTick
from app.intel.early.normalize import Tk
from app.intel.store import insert_ignore
from tests.intel_helpers import T0, run_db

STREAM = "sirb:intel:capture"


def S(**kw):
    base = {"intel_bus_max_retries": 3, "intel_bus_claim_idle_ms": 0}
    base.update(kw)
    return Settings(_env_file=None).model_copy(update=base)


def msg(seq, key=None, epoch="e1"):
    return Message("capture", key or f"k{seq}", {"n": seq}, epoch=epoch, seq=seq, produced_at=float(seq)).fields()


def writer(sf, fail=None):
    """An idempotent handler (insert_ignore on a natural key), like every research handler. `fail(m, state)` may
    raise after the rows are added and before the commit."""
    state = {"calls": 0}

    async def handle(m):
        state["calls"] += 1
        async with sf() as s:
            await insert_ignore(s, EdTick, [Tk("solana", f"Q{m.key}", "swap", T0 + timedelta(seconds=i), "receipt",
                                               "test", Decimal("1"), tx=f"{m.key}-{i}").row(None, T0)
                                            for i in range(3)], ["tick_key"])
            if fail:
                fail(m, state)
            await s.commit()
    return handle, state


async def rows(sf):
    async with sf() as s:
        return int((await s.execute(select(func.count()).select_from(EdTick))).scalar())


def consumer(bus, handler, name="w1", **kw):
    c = Consumer(bus, S(**kw), "capture", handler, consumer=name)
    c._last_claim = -1e9
    return c


def test_crash_before_commit_leaves_nothing_and_redelivery_writes_once():
    async def body(sf):
        bus = MemoryBus()
        await bus.add(STREAM, msg(1))

        def boom(m, st):
            if st["calls"] == 1:
                raise RuntimeError("process died mid-batch")
        h, st = writer(sf, boom)
        c = consumer(bus, h)
        await c.poll(block_ms=0)
        assert await rows(sf) == 0 and await bus.pending_count(STREAM, GROUP) == 1     # rolled back, still pending
        c._last_claim = -1e9
        await c.poll(block_ms=0)
        assert await rows(sf) == 3 and await bus.pending_count(STREAM, GROUP) == 0
    run_db(body)


def test_crash_after_commit_before_ack_is_redelivered_and_applied_once():
    class AckFails(MemoryBus):
        broken = True

        async def ack(self, stream, group, ids):
            if self.broken:
                self.broken = False
                raise ConnectionError("worker died after commit")
            await super().ack(stream, group, ids)

    async def body(sf):
        bus = AckFails()
        await bus.add(STREAM, msg(1))
        h, st = writer(sf)
        try:
            await consumer(bus, h).poll(block_ms=0)
        except ConnectionError:
            pass
        assert await rows(sf) == 3 and await bus.pending_count(STREAM, GROUP) == 1
        c2 = consumer(bus, h, name="w1")                     # the restarted worker
        await c2.poll(block_ms=0)
        assert st["calls"] == 2 and await rows(sf) == 3        # handled twice, stored once
        assert await bus.pending_count(STREAM, GROUP) == 0
    run_db(body)


def test_database_outage_never_dead_letters_good_messages_even_across_a_restart():
    async def body(sf):
        bus = MemoryBus()
        await bus.add(STREAM, msg(1))
        down = {"on": True}

        def outage(m, st):
            if down["on"]:
                raise OperationalError("INSERT", {}, ConnectionRefusedError("could not connect to server"))
        h, st = writer(sf, outage)
        c = consumer(bus, h)
        for _ in range(8):                                    # far more deliveries than max_retries (3)
            c.outage_until = 0
            c._last_claim = -1e9
            await c.poll(block_ms=0)
        assert c.stats["dead_lettered"] == 0 and c.stats["transient_failures"] == 8
        assert await bus.xlen("sirb:intel:dlq") == 0 and await bus.pending_count(STREAM, GROUP) == 1
        c2 = consumer(bus, h, name="w1")                     # restart while the database is still down
        await c2.poll(block_ms=0)
        assert c2.stats["dead_lettered"] == 0
        down["on"] = False
        c3 = consumer(bus, h, name="w1")
        await c3.poll(block_ms=0)
        assert await rows(sf) == 3 and c3.stats["processed"] == 1
    run_db(body)


def test_outage_backs_off_instead_of_spinning():
    async def body(sf):
        bus = MemoryBus()
        await bus.add(STREAM, msg(1))

        def outage(m, st):
            raise ConnectionRefusedError("database down")
        h, st = writer(sf, outage)
        c = consumer(bus, h)
        await c.poll(block_ms=0)
        calls = st["calls"]
        assert await c.poll(block_ms=0) == 0 and st["calls"] == calls      # inside the back-off: no read at all
    run_db(body)


def test_bad_statement_is_not_transient_and_reaches_the_retry_limit():
    assert not is_transient(OperationalError("SELECT", {}, Exception("no such table: x")))
    assert is_transient(OperationalError("SELECT", {}, Exception("server closed the connection unexpectedly")))
    assert is_transient(TimeoutError()) and not is_transient(ValueError("bad body"))

    async def body(sf):
        bus = MemoryBus()
        await bus.add(STREAM, msg(1))

        def poison(m, st):
            raise ValueError("cannot apply this message")
        h, _ = writer(sf, poison)
        c = consumer(bus, h)
        for _ in range(6):
            c._last_claim = -1e9
            await c.poll(block_ms=0)
        assert c.stats["dead_lettered"] == 1 and await bus.xlen("sirb:intel:dlq") == 1
        assert await rows(sf) == 0
    run_db(body)


def test_partial_batch_failure_acks_the_good_messages_only():
    async def body(sf):
        bus = MemoryBus()
        for i in (1, 2, 3):
            await bus.add(STREAM, msg(i))

        def second_fails(m, st):
            if m.seq == 2:
                raise ValueError("bad")
        h, _ = writer(sf, second_fails)
        c = consumer(bus, h)
        await c.poll(count=10, block_ms=0)
        assert c.stats["processed"] == 2 and await rows(sf) == 6
        assert await bus.pending_count(STREAM, GROUP) == 1
    run_db(body)


def test_duplicate_and_out_of_order_delivery_apply_once_and_keep_the_checkpoint_monotonic():
    async def body(sf):
        bus = MemoryBus()
        for i in (1, 3, 2, 3):                             # 2 arrives late, 3 twice
            await bus.add(STREAM, msg(i))
        h, _ = writer(sf)
        c = consumer(bus, h)
        await c.poll(count=10, block_ms=0)
        assert c.stats["processed"] == 4 and await rows(sf) == 9          # 3 distinct keys x 3 rows
        assert c.cp.seq == 3
        # 2 was counted as lost when 3 arrived first, then arrived: the gap report over-counts, never under-counts
        assert c.stats["lost_messages"] == 1
    run_db(body)


def test_redis_restart_recreates_the_group_and_reports_the_lost_entries_as_a_gap():
    async def body(sf):
        bus = MemoryBus()
        await bus.add(STREAM, msg(1))
        gaps = []

        async def on_gap(kind, detail):
            gaps.append((kind, detail.get("messages")))
        h, _ = writer(sf)
        c = Consumer(bus, S(), "capture", h, consumer="w1", on_gap=on_gap)
        await c.poll(block_ms=0)
        bus.streams.clear()
        bus.groups.clear()                                  # Redis restarted without persistence
        await bus.add(STREAM, msg(4))                       # 2 and 3 were in Redis and are gone
        await c.poll(block_ms=0)
        assert c.stats["processed"] == 2 and ("transport_gap", 2) in gaps
    run_db(body)


def test_an_entry_trimmed_while_pending_is_reported_as_lost_not_skipped():
    async def body(sf):
        bus = MemoryBus()
        await bus.add(STREAM, msg(1))
        await bus.ensure_group(STREAM, GROUP)
        await bus.read_new(STREAM, GROUP, "dead", 10)        # delivered to a consumer that died
        bus.streams[STREAM].clear()                          # then MAXLEN trimmed it
        gaps = []

        async def on_gap(kind, detail):
            gaps.append(detail)
        h, _ = writer(sf)
        c = Consumer(bus, S(), "capture", h, consumer="w2", on_gap=on_gap)
        c._last_claim = -1e9
        await c.poll(block_ms=0)
        assert c.stats["lost_messages"] == 1 and gaps and gaps[0]["messages"] == 1
        assert await bus.pending_count(STREAM, GROUP) == 0
    run_db(body)
