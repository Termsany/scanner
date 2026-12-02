"""Configurable retention. High-volume rows (observations, snapshots, price points, quality events) are kept
INTEL_RETENTION_DAYS; decisions and their results (signal events, outcomes, backtests) INTEL_RETENTION_SIGNAL_DAYS.

A feature snapshot or price point still referenced by a kept signal event is never deleted, so the history a
signal was decided on, and the path its outcome was measured on, survive as long as the signal does."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, delete, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.intel.models import (
    BacktestRun,
    CandidateObservation,
    DataQualityEvent,
    FeatureSnapshot,
    PriceObservation,
    SignalEvent,
)


async def apply_retention(session: AsyncSession, settings: Any, now: datetime | None = None) -> dict[str, int]:
    now = now or datetime.now(timezone.utc)
    short = now - timedelta(days=max(1, settings.intel_retention_days))
    long_ = now - timedelta(days=max(settings.intel_retention_days, settings.intel_retention_signal_days))
    out: dict[str, int] = {}

    r = await session.execute(delete(CandidateObservation).where(CandidateObservation.observed_at < short))
    out["observations"] = r.rowcount or 0
    r = await session.execute(delete(DataQualityEvent).where(DataQualityEvent.observed_at < short))
    out["quality_events"] = r.rowcount or 0
    r = await session.execute(delete(SignalEvent).where(SignalEvent.signal_time < long_))   # outcomes cascade
    out["signal_events"] = r.rowcount or 0
    r = await session.execute(delete(BacktestRun).where(BacktestRun.created_at < long_))    # trades cascade
    out["backtest_runs"] = r.rowcount or 0
    r = await session.execute(delete(FeatureSnapshot).where(
        FeatureSnapshot.observed_at < short,
        ~exists(select(SignalEvent.id).where(SignalEvent.feature_snapshot_id == FeatureSnapshot.id))))
    out["feature_snapshots"] = r.rowcount or 0
    r = await session.execute(delete(PriceObservation).where(
        PriceObservation.ts < short,
        ~exists(select(SignalEvent.id).where(and_(
            SignalEvent.chain == PriceObservation.chain, SignalEvent.token_address == PriceObservation.token_address,
            SignalEvent.signal_time <= PriceObservation.ts)))))
    out["price_points"] = r.rowcount or 0
    return out
