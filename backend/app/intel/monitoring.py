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


PIPELINE_DQ = ("transport_gap", "producer_dropped", "capture_dropped", "dead_letter", "research_throttled",
               "pipeline_alert")
WORKER_STALE_S = 180.0              # the worker writes its database heartbeat about once a minute
PUBLISHER_STALE_S = 240.0           # the worker copies the publisher's metrics with that heartbeat


async def pipeline(session: AsyncSession, settings: Any, now: datetime | None = None) -> dict[str, Any]:
    """The research hand-over in production: the scanner publisher's own metrics (stored by the worker as job
    `publisher:scanner`), the worker heartbeat (`worker:research`: backlog, oldest entry, throttling, per-stream
    gaps), the last 24 h of gap / drop / throttle / alert rows, and the alerts that hold right now."""
    now = now or datetime.now(timezone.utc)
    d1 = now - timedelta(days=1)
    rows = {r.job: r for r in (await session.execute(select(JobCheckpoint).where(
        JobCheckpoint.job.in_(("publisher:scanner", "worker:research"))))).scalars()}
    pub_row, w_row = rows.get("publisher:scanner"), rows.get("worker:research")
    pub = dict(pub_row.state or {}) if pub_row else None
    ws = dict(w_row.state or {}) if w_row else None
    pub_age, w_age = _age(pub_row.heartbeat_at if pub_row else None, now), _age(w_row.heartbeat_at if w_row else None, now)

    counts: dict[str, int] = {k: 0 for k in PIPELINE_DQ}
    for kind, n in (await session.execute(
            select(DataQualityEvent.kind, func.sum(DataQualityEvent.count))
            .where(DataQualityEvent.observed_at >= d1, DataQualityEvent.kind.in_(PIPELINE_DQ))
            .group_by(DataQualityEvent.kind))).all():
        counts[kind] = int(n or 0)
    recent = (await session.execute(
        select(DataQualityEvent.provider, DataQualityEvent.detail, DataQualityEvent.observed_at)
        .where(DataQualityEvent.kind == "pipeline_alert", DataQualityEvent.observed_at >= d1)
        .order_by(DataQualityEvent.observed_at.desc()).limit(50))).all()

    wanted = bool(settings.intel_capture_enabled or settings.intel_discovery_enabled)
    alerts: list[dict[str, Any]] = []
    if wanted and (w_age is None or w_age > WORKER_STALE_S):
        alerts.append({"check": "worker_heartbeat", "severity": "FAIL",
                       "text": "research worker heartbeat missing" if w_age is None else
                       f"research worker heartbeat {w_age:.0f} s old"})
    if wanted and (pub_age is None or pub_age > PUBLISHER_STALE_S):
        alerts.append({"check": "publisher_metrics", "severity": "FAIL",
                       "text": "no publisher metrics from the scanner" if pub_age is None else
                       f"publisher metrics {pub_age:.0f} s old"})
    gates = (ws or {}).get("health_gates") or {}
    for k, c in (gates.get("checks") or {}).items():
        if c.get("status") in ("FAIL", "WARN") and (k.startswith(("publisher_", "queue_", "stream_", "research_"))):
            alerts.append({"check": k, "severity": c["status"], "value": c.get("value"),
                           "text": f"{k} {c.get('value')} (warn {c.get('warn')}, fail {c.get('fail')})"})
    status = "FAIL" if any(a["severity"] == "FAIL" for a in alerts) else \
        "WARN" if alerts else ("OK" if wanted and pub and ws else "UNKNOWN" if wanted else "OFF")

    streams = {k: {key: v.get(key) for key in ("processed", "gaps", "lost_messages", "producer_dropped",
                                               "dead_lettered", "consuming", "checkpoint_seq")}
               for k, v in ((ws or {}).get("streams") or {}).items()}
    return {
        "status": status, "research_enabled": wanted,
        "publisher": None if pub is None else {
            "heartbeat_age_s": pub_age, "metrics_age_s": pub.get("age_s"), "epoch": pub.get("epoch"),
            "handover_us": pub.get("handover_us"), "publish_ms": pub.get("publish_ms"), "queue": pub.get("queue"),
            "drops": pub.get("drops"), "window": pub.get("window"), "counters": pub.get("counters"),
            "bus_down": pub.get("bus_down")},
        "worker": None if ws is None else {
            "heartbeat_age_s": w_age, "consumer": ws.get("consumer"), "paused": ws.get("paused"),
            "throttled": ws.get("throttled"), "backlog": ws.get("backlog"), "oldest_age_s": ws.get("oldest_age_s"),
            "db_ping_ms": ws.get("db_ping_ms"), "rss_mb": ws.get("rss_mb"), "gates_status": gates.get("status")},
        "streams": streams,
        "last_24h": counts,
        "alerts": alerts,
        "alert_log": [{"check": p, "at": t.isoformat() if t else None, "value": (d or {}).get("value"),
                       "fail": (d or {}).get("fail")} for p, d, t in recent],
    }
