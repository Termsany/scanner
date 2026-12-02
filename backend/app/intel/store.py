"""Idempotent writes: INSERT ... ON CONFLICT DO NOTHING on PostgreSQL and SQLite, plus data-quality events."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.intel.models import DataQualityEvent, JobCheckpoint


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
    for i in range(0, len(uniq), 500):
        stmt = _insert(session, model).values(uniq[i:i + 500]).on_conflict_do_nothing(index_elements=conflict)
        res = await session.execute(stmt)
        inserted += max(res.rowcount or 0, 0)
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
