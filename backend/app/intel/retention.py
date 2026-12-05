"""Configurable retention. High-volume rows (observations, snapshots, price points, quality events) are kept
INTEL_RETENTION_DAYS; decisions and their results (signal events, outcomes, backtests) INTEL_RETENTION_SIGNAL_DAYS.

A feature snapshot or price point still referenced by a kept signal event is never deleted, so the history a
signal was decided on, and the path its outcome was measured on, survive as long as the signal does."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, delete, exists, or_, select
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

    out["observations"] = await batched_delete(session, CandidateObservation, CandidateObservation.observed_at < short)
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
    out.update(await sm_retention(session, settings, now))
    out.update(await alpha_v2_retention(session, settings, now))
    return out


async def alpha_v2_retention(session: AsyncSession, settings: Any, now: datetime) -> dict[str, int]:
    """Alpha V2 evaluations older than INTEL_ALPHA_V2_RETENTION_DAYS go, except the ones something points at:

    * the first evaluation of each comparison-population event (the event is decided on it; later passes of the
      same sampled hour or episode carry the same event id and add nothing to the comparison);
    * evaluations named by an episode (first / last) or by a status transition (the audit trail).

    Those stay as long as signal events. Configs, signals, transitions, phase transitions and regimes are small and
    kept. (Phase 9: before, every evaluation linked to an event or an episode was kept for a year, ~12 per sampled
    token-hour, so Alpha V2 storage was not bounded by its retention setting.)"""
    from sqlalchemy.orm import aliased

    from app.intel.alpha.models import Av2Episode, Av2Evaluation, Av2Transition

    E = Av2Evaluation
    cut = now - timedelta(days=max(3, int(getattr(settings, "intel_alpha_v2_retention_days", 30))))
    long_ = now - timedelta(days=max(settings.intel_retention_days, settings.intel_retention_signal_days))
    earlier = aliased(E)
    not_anchor = or_(E.population_event_id.is_(None), exists().where(
        earlier.population_event_id == E.population_event_id, earlier.id < E.id))
    named = or_(exists().where(Av2Transition.eval_id == E.id),
                exists().where(or_(Av2Episode.first_eval_id == E.id, Av2Episode.last_eval_id == E.id)))
    n = await batched_delete(session, E, E.as_of < cut, not_anchor, ~named)
    n += await batched_delete(session, E, E.as_of < long_)
    return {"av2_evaluations": n}


async def batched_delete(session: AsyncSession, model: Any, *conds: Any, batch: int = 5_000) -> int:
    """Delete in batches of `batch` rows, committing after each, so a large retention run never holds one long
    transaction (row locks, a WAL burst, replication lag). Idempotent: a stopped run resumes where it left off."""
    total = 0
    while True:
        ids = select(model.id).where(*conds).limit(batch).scalar_subquery()
        r = await session.execute(delete(model).where(model.id.in_(ids)))
        n = r.rowcount or 0
        total += n
        await session.commit()
        if n < batch:
            return total


async def sm_retention(session: AsyncSession, settings: Any, now: datetime) -> dict[str, int]:
    """Smart Money V2: movements, edges, metric / cluster snapshots, token scores and insider signals older than
    INTEL_SM_RETENTION_DAYS go. The registry event log, discoveries and wallet entries are kept (they are the
    point-in-time history and are small); entries keep their research event as long as signal events live."""
    from app.intel.sm.models import SmCluster, SmEdge, SmInsiderSignal, SmTokenScore, SmWalletMetrics, SmWalletTx

    cut = now - timedelta(days=max(7, getattr(settings, "intel_sm_retention_days", 180)))
    out: dict[str, int] = {}
    for name, model, col in (("sm_wallet_txs", SmWalletTx, SmWalletTx.detected_at),
                             ("sm_edges", SmEdge, SmEdge.available_at),
                             ("sm_wallet_metrics", SmWalletMetrics, SmWalletMetrics.as_of),
                             ("sm_clusters", SmCluster, SmCluster.as_of),
                             ("sm_token_scores", SmTokenScore, SmTokenScore.observed_at),
                             ("sm_insider_signals", SmInsiderSignal, SmInsiderSignal.observed_at)):
        r = await session.execute(delete(model).where(col < cut))
        out[name] = r.rowcount or 0
    return out
