"""Idempotent writes: INSERT ... ON CONFLICT DO NOTHING on PostgreSQL and SQLite, plus data-quality events."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.intel.models import DataQualityEvent, JobCheckpoint


INSERT_CHUNK = 200


def _insert(session: AsyncSession, model: Any):
    name = session.bind.dialect.name if session.bind is not None else "sqlite"
    if name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    return insert(model)


async def insert_ignore(session: AsyncSession, model: Any, rows: list[dict[str, Any]],
                        conflict: list[str]) -> int:
    """Insert rows, skipping any that collide on `conflict` (a unique constraint). Returns how many were new.

    Rows are de-duplicated in memory first (same conflict key twice in one batch counts as a duplicate)."""
    if not rows:
        return 0
    seen: set[tuple] = set()
    uniq = []
    for r in rows:
        k = tuple(r.get(c) for c in conflict)
        if k in seen:
            continue
        seen.add(k)
        uniq.append(r)
    # a multi-row VALUES needs the same columns in every row: fill gaps with the column default (or NULL)
    cols = model.__table__.columns
    keys = {k for r in uniq for k in r}
    for r in uniq:
        for k in keys - r.keys():
            d = cols[k].default
            r[k] = None if d is None else (d.arg(None) if d.is_callable else d.arg)
    inserted = 0
    # One cached statement executed for many rows ("insertmanyvalues"): compiled once instead of one multi-row
    # VALUES statement per chunk (that compilation was the largest event-loop stall in the contention benchmark).
    # RETURNING the primary key gives the exact number of new rows on both PostgreSQL and SQLite.
    import asyncio

    pk = list(model.__table__.primary_key.columns)
    stmt = _insert(session, model.__table__).on_conflict_do_nothing(index_elements=conflict).returning(*pk)
    for i in range(0, len(uniq), INSERT_CHUNK):
        res = await session.execute(stmt, uniq[i:i + INSERT_CHUNK])
        inserted += len(res.all())
        if i + INSERT_CHUNK < len(uniq):
            await asyncio.sleep(0)
    return inserted


def dq(session: AsyncSession, kind: str, *, provider: str | None = None, chain: str | None = None,
       token: str | None = None, count: int = 1, detail: dict[str, Any] | None = None,
       at: datetime | None = None) -> None:
    session.add(DataQualityEvent(kind=kind, provider=provider, chain=chain, token_address=token, count=count,
                                 detail=detail, observed_at=at or datetime.now(timezone.utc)))


async def checkpoint(session: AsyncSession, job: str) -> JobCheckpoint:
    row = await session.get(JobCheckpoint, job)
    if row is None:
        row = JobCheckpoint(job=job, state={}, requests_used=0, status="idle")
        session.add(row)
        await session.flush()
    return row


async def heartbeat(session: AsyncSession, job: str, **state: Any) -> None:
    row = await checkpoint(session, job)
    row.heartbeat_at = datetime.now(timezone.utc)
    row.status = "running"
    if state:
        row.state = {**(row.state or {}), **state}


async def ids_by_key(session: AsyncSession, model: Any, key_col: str, keys: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    col = getattr(model, key_col)
    for i in range(0, len(keys), 500):
        for k, i_ in (await session.execute(select(col, model.id).where(col.in_(keys[i:i + 500])))).all():
            out[k] = i_
    return out


_GATE: dict[int, Any] = {}


def intel_slot(settings: Any):
    """One of INTEL_MAX_DB_SESSIONS slots shared by the intel background loops (outcomes, smart money), so
    research can never hold more than that many pooled connections the scanner and API also need."""
    import asyncio

    loop = asyncio.get_running_loop()
    sem = _GATE.get(id(loop))
    if sem is None:
        sem = _GATE[id(loop)] = asyncio.Semaphore(max(1, int(getattr(settings, "intel_max_db_sessions", 2))))
    return sem


async def acquire_lease(session: AsyncSession, job: str, owner: str, ttl_s: float,
                        now: datetime | None = None) -> bool:
    """Atomic lease on a job row (one conditional UPDATE: row lock on PostgreSQL, database lock on SQLite).
    True when `owner` now holds it: it was free, expired, or already ours. Commit to publish it."""
    from datetime import timedelta

    from sqlalchemy import or_, update

    now = now or datetime.now(timezone.utc)
    await insert_ignore(session, JobCheckpoint, [{"job": job, "status": "idle"}], ["job"])
    r = await session.execute(update(JobCheckpoint).where(
        JobCheckpoint.job == job,
        or_(JobCheckpoint.lease_until.is_(None), JobCheckpoint.lease_until < now, JobCheckpoint.lease_owner == owner))
        .values(lease_owner=owner, lease_until=now + timedelta(seconds=ttl_s)))
    return (r.rowcount or 0) == 1


async def release_lease(session: AsyncSession, job: str, owner: str) -> None:
    from sqlalchemy import update

    await session.execute(update(JobCheckpoint).where(JobCheckpoint.job == job, JobCheckpoint.lease_owner == owner)
                          .values(lease_owner=None, lease_until=None))
