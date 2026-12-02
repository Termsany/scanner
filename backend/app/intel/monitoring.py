"""Health of the research pipeline, read from its own tables (cheap aggregate queries, no provider calls)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.intel.capture import TRACK_DAYS, TRACK_GRACE, table_counts
from app.intel.features import FEATURE_NAMES, utc
from app.intel.models import (
    BacktestRun,
    CandidateObservation,
    DataQualityEvent,
    IntelSignalOutcome,
    JobCheckpoint,
    SignalEvent,
    State,
)

FLAGS = ("intel_capture_enabled", "intel_outcomes_enabled", "intel_shadow_enabled", "intel_research_min_score",
         "intel_negative_sample_rate", "intel_retention_days", "intel_retention_signal_days", "intel_sm_enabled",
         "intel_sm_sync_enabled", "intel_sm_retention_days")


def _age(t: datetime | None, now: datetime) -> float | None:
    return None if t is None else round((now - utc(t)).total_seconds(), 1)


async def health(session: AsyncSession, settings: Any, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    h1, d1 = now - timedelta(hours=1), now - timedelta(days=1)

    async def count(model, *where) -> int:
        return int((await session.execute(select(func.count()).select_from(model).where(*where))).scalar() or 0)

    dq_rows = (await session.execute(
        select(DataQualityEvent.kind, DataQualityEvent.provider, func.sum(DataQualityEvent.count))
        .where(DataQualityEvent.observed_at >= d1).group_by(DataQualityEvent.kind, DataQualityEvent.provider))).all()
    dq24: dict[str, Any] = {}
    for kind, prov, n in dq_rows:
        dq24.setdefault(kind, {})[prov or "-"] = int(n or 0)
    miss = (await session.execute(select(DataQualityEvent.count, DataQualityEvent.detail).where(
        DataQualityEvent.kind == "missing_field", DataQualityEvent.observed_at >= d1))).all()
    snaps = sum(int((d or {}).get("snapshots") or 0) for _, d in miss)
    missing_rate = round(sum(c for c, _ in miss) / (snaps * len(FEATURE_NAMES)), 4) if snaps else None

    last_obs = (await session.execute(select(func.max(CandidateObservation.observed_at)))).scalar()
    last_out = (await session.execute(select(func.max(IntelSignalOutcome.computed_at)))).scalar()
    overdue_cut = now - timedelta(days=TRACK_DAYS) - TRACK_GRACE
    runs = (await session.execute(select(BacktestRun.status, BacktestRun.duration_s)
                                  .order_by(BacktestRun.created_at.desc()).limit(50))).all()
    durs = [d for s, d in runs if s == "done" and d is not None]
    workers = {r.job: {"status": r.status, "heartbeat_age_s": _age(r.heartbeat_at, now), "cursor": r.cursor,
                       "requests_used": r.requests_used, "state": r.state}
               for r in (await session.execute(select(JobCheckpoint))).scalars()}
    events_by_mode = dict((await session.execute(select(SignalEvent.mode, func.count())
                                                 .where(SignalEvent.created_at >= d1).group_by(SignalEvent.mode))).all())
    return {
        "flags": {f: getattr(settings, f) for f in FLAGS},
        "throughput": {"observations_1h": await count(CandidateObservation, CandidateObservation.observed_at >= h1),
                       "observations_24h": await count(CandidateObservation, CandidateObservation.observed_at >= d1),
                       "events_24h_by_mode": events_by_mode},
        "freshness": {"last_observation_age_s": _age(last_obs, now), "last_outcome_age_s": _age(last_out, now)},
        "missing_feature_rate_24h": missing_rate,
        "quality_24h": dq24,
        "provider_failures_24h": dq24.get("provider_error", {}),
        "rate_limited_24h": dq24.get("rate_limited", {}),
        "duplicates_24h": sum(dq24.get("duplicate", {}).values()),
        "captures_dropped_24h": sum(dq24.get("capture_dropped", {}).values()),
        "outcome_backlog": {"tracking": await count(SignalEvent, SignalEvent.state == State.TRACKING),
                            "overdue": await count(SignalEvent, SignalEvent.state == State.TRACKING,
                                                   SignalEvent.signal_time < overdue_cut)},
        "backtests": {"queued": sum(1 for s, _ in runs if s == "queued"),
                      "running": sum(1 for s, _ in runs if s == "running"),
                      "failed_recent": sum(1 for s, _ in runs if s == "failed"),
                      "duration_s_avg": round(sum(durs) / len(durs), 3) if durs else None,
                      "duration_s_max": max(durs) if durs else None},
        "storage_rows": await table_counts(session),
        "workers": workers,
    }
