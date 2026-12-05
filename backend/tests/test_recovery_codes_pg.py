"""Recovery-code concurrency on a real PostgreSQL (app.recovery). Skipped without TEST_PG_URL; CI runs it in the
intel-integration job against its PostgreSQL service. The SQLite race test in test_recovery_codes.py serialises
writers on a file lock; this one checks PostgreSQL's own row locking under READ COMMITTED, the production setting.

  TEST_PG_URL  postgresql+asyncpg://user:pass@host:5432/db   (only the recovery_codes table is dropped and recreated)
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import recovery
from app.models import RecoveryCode

PG = os.environ.get("TEST_PG_URL")
pytestmark = pytest.mark.skipif(not PG, reason="TEST_PG_URL not set (runs in CI with a PostgreSQL service)")
TABLE = RecoveryCode.__table__


def run(body):
    async def go():
        eng = create_async_engine(PG, pool_size=30, max_overflow=10)
        async with eng.begin() as c:
            await c.run_sync(lambda sc: TABLE.drop(sc, checkfirst=True))
            await c.run_sync(lambda sc: TABLE.create(sc))
        try:
            return await body(eng, async_sessionmaker(eng, expire_on_commit=False))
        finally:
            async with eng.begin() as c:
                await c.run_sync(lambda sc: TABLE.drop(sc, checkfirst=True))
            await eng.dispose()
    return asyncio.run(go())


async def _codes(sf, uid: int, n: int) -> list[str]:
    async with sf() as s:
        codes = await recovery.replace_codes(s, uid, n)
        await s.commit()
    return codes


async def _attempt(sf, uid: int, code: str, ip: str = "198.51.100.7") -> bool:
    async with sf() as s:
        return await recovery.consume(s, uid, code, ip)


def test_pg_many_concurrent_uses_of_one_code_let_exactly_one_through():
    async def body(eng, sf):
        codes = await _codes(sf, 7, 4)
        # 25 separate connections race with the same code, 2 more with another (one upper, one lower case)
        wins = await asyncio.gather(*[_attempt(sf, 7, codes[0]) for _ in range(25)])
        other = await asyncio.gather(_attempt(sf, 7, codes[1]), _attempt(sf, 7, codes[1].lower()))
        async with sf() as s:
            st = await recovery.status(s, 7)
            used = (await s.execute(select(RecoveryCode.used_ip).where(RecoveryCode.used_at.is_not(None)))).all()
        return wins, other, st, used
    wins, other, st, used = run(body)
    assert wins.count(True) == 1
    assert other.count(True) == 1
    assert st["remaining"] == 2 and st["total"] == 4
    assert len(used) == 2 and all(ip == ("198.51.100.7",) for ip in used)


def test_pg_second_use_waits_for_the_first_and_then_fails():
    """Deterministic: the first transaction has flipped used_at but not committed; the second request blocks on the
    row lock, then re-checks `used_at IS NULL` after the commit and is refused."""
    async def body(eng, sf):
        codes = await _codes(sf, 9, 1)
        h = recovery.code_hash(9, codes[0])
        first = sf()
        res = await first.execute(update(RecoveryCode)
                                  .where(RecoveryCode.code_hash == h, RecoveryCode.used_at.is_(None))
                                  .values(used_at=datetime.now(timezone.utc))
                                  .execution_options(synchronize_session=False))
        assert res.rowcount == 1
        second = asyncio.create_task(_attempt(sf, 9, codes[0]))
        await asyncio.sleep(1.0)
        waited = not second.done()                         # blocked on the row lock, not answered from a snapshot
        await first.commit()
        await first.close()
        return waited, await asyncio.wait_for(second, 10)
    waited, second_ok = run(body)
    assert waited is True
    assert second_ok is False


def test_pg_rolled_back_use_leaves_the_code_usable_once():
    async def body(eng, sf):
        codes = await _codes(sf, 11, 1)
        h = recovery.code_hash(11, codes[0])
        async with sf() as s:                              # flipped, then rolled back (e.g. the request failed)
            res = await s.execute(update(RecoveryCode)
                                  .where(RecoveryCode.code_hash == h, RecoveryCode.used_at.is_(None))
                                  .values(used_at=datetime.now(timezone.utc), used_ip="rolled-back")
                                  .execution_options(synchronize_session=False))
            assert res.rowcount == 1
            await s.rollback()
        wins = await asyncio.gather(*[_attempt(sf, 11, codes[0]) for _ in range(10)])
        return wins
    assert run(body).count(True) == 1


def test_pg_new_set_racing_with_use_never_lets_an_old_code_through_afterwards():
    async def body(eng, sf):
        old = await _codes(sf, 13, 3)

        async def rotate():
            async with sf() as s:
                new = await recovery.replace_codes(s, 13, 3)
                await s.commit()
                return new
        results = await asyncio.gather(rotate(), *[_attempt(sf, 13, old[0]) for _ in range(8)])
        new, uses = results[0], results[1:]
        after_old = await asyncio.gather(*[_attempt(sf, 13, c) for c in old])
        after_new = await _attempt(sf, 13, new[0])
        async with sf() as s:
            st = await recovery.status(s, 13)
        return uses, after_old, after_new, st
    uses, after_old, after_new, st = run(body)
    assert uses.count(True) <= 1                            # at most once, and only before the new set committed
    assert after_old == [False, False, False]               # the old set is gone
    assert after_new is True
    assert st["total"] == 3 and st["remaining"] == 2


def test_pg_a_code_only_works_for_its_own_account():
    async def body(eng, sf):
        a = await _codes(sf, 21, 1)
        await _codes(sf, 22, 1)
        cross = await asyncio.gather(*[_attempt(sf, 22, a[0]) for _ in range(5)])
        own = await _attempt(sf, 21, a[0])
        return cross, own
    cross, own = run(body)
    assert cross == [False] * 5 and own is True
