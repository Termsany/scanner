"""Load backtest datasets from the database (look-ahead safe) and run backtests as bounded background jobs.

Look-ahead: an event's features come from its feature snapshot only when snapshot.available_at <= signal_time;
otherwise the features are dropped (None) and a `lookahead_blocked` quality event is counted. Price paths only
include points after the signal (the simulator also refuses to fill before decision + latency).

Survivorship: events are loaded whatever happened to the token (dead, vanished, no data); a token with no path is
kept and simply cannot fill (`no_fill_price`), it is never silently removed.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
import time
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.intel import FEATURE_SCHEMA_VERSION
from app.intel.backtest import (
    ASSUMPTIONS,
    Backtester,
    BTEvent,
    StrategyConfig,
    dataset_version,
    sensitivity,
    summarize,
)
from app.intel.features import utc
from app.intel.models import (
    BacktestRun,
    BacktestTrade,
    FeatureSnapshot,
    PriceObservation,
    SignalEvent,
    StrategyVersion,
)
from app.intel.outcomes import Point
from app.intel.stats import chrono_split, guard_test_split, portfolio_metrics, random_baseline
from app.intel.store import dq

log = logging.getLogger("intel.runner")
_sem: asyncio.Semaphore | None = None


def git_commit() -> str | None:
    try:
        root = Path(__file__).resolve().parents[3]
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True,
                              timeout=5).stdout.strip() or None
    except Exception:
        return None


def _f(v: Decimal | float | None) -> float | None:
    return None if v is None else float(v)


async def load_events(session: AsyncSession, *, strategy_ids: tuple[str, ...], start: datetime | None = None,
                      end: datetime | None = None, max_events: int = 200_000,
                      path_days: float = 7.0) -> tuple[list[BTEvent], dict[str, int]]:
    q = select(SignalEvent).where(SignalEvent.strategy_id.in_(strategy_ids))
    if start:
        q = q.where(SignalEvent.signal_time >= start)
    if end:
        q = q.where(SignalEvent.signal_time < end)
    evs = (await session.execute(q.order_by(SignalEvent.signal_time, SignalEvent.id).limit(max_events)))\
        .scalars().all()
    snap_ids = [e.feature_snapshot_id for e in evs if e.feature_snapshot_id]
    snaps: dict[int, FeatureSnapshot] = {}
    for i in range(0, len(snap_ids), 500):
        for s in (await session.execute(select(FeatureSnapshot).where(FeatureSnapshot.id.in_(snap_ids[i:i + 500]))))\
                .scalars():
            snaps[s.id] = s
    stats = {"events": len(evs), "lookahead_blocked": 0, "no_features": 0, "no_path": 0}
    out: list[BTEvent] = []
    for e in evs:
        t0 = utc(e.signal_time)
        s = snaps.get(e.feature_snapshot_id or -1)
        feats, hard = None, None
        if s is None:
            stats["no_features"] += 1
        elif utc(s.available_at) > t0:
            stats["lookahead_blocked"] += 1
        else:
            feats, hard = dict(s.features or {}), s.score_hard_fail
        rows = (await session.execute(select(PriceObservation).where(
            PriceObservation.chain == e.chain, PriceObservation.token_address == e.token_address,
            PriceObservation.ts > t0, PriceObservation.ts <= t0 + timedelta(days=path_days))
            .order_by(PriceObservation.ts, PriceObservation.source))).scalars().all()
        if not rows:
            stats["no_path"] += 1
        path = tuple(Point(ts=utc(r.ts), price=_f(r.price_usd), high=_f(r.high_usd), low=_f(r.low_usd),
                           liquidity=_f(r.liquidity_usd), present=r.present, interval_s=r.interval_s) for r in rows)
        out.append(BTEvent(id=e.id, time=t0, strategy_id=e.strategy_id, chain=e.chain, token=e.token_address,
                           score=e.score, entry_ref_price=_f(e.entry_price_usd), features=feats, path=path,
                           hard_fail=hard))
    if stats["lookahead_blocked"]:
        dq(session, "lookahead_blocked", count=stats["lookahead_blocked"], detail={"where": "backtest load"})
    return out, stats


def run_sync(events: list[BTEvent], cfg: StrategyConfig, *, with_sensitivity: bool = True) -> dict[str, Any]:
    """Pure CPU part (runs in a worker thread)."""
    res = Backtester(cfg).run(events)
    summary = summarize(res, cfg)
    summary["portfolio"] = portfolio_metrics(res["equity_curve"], cfg.portfolio.starting_equity_usd)
    eligible = [e for e in events if Backtester(cfg).wants(e) in (None, "score")]
    k = summary["n_filled"] + summary["n_failed"]
    if eligible and k:
        rnd = random_baseline([replace(e, score=cfg.entry.min_score) for e in eligible], k, cfg.seed)
        b = summarize(Backtester(cfg).run(rnd), cfg)
        summary["baseline_random_same_count"] = {"net": b["net"], "gross": b["gross"]}
    if with_sensitivity and events:
        summary["sensitivity"] = sensitivity(events, cfg)
    return {"summary": summary, "trades": res["trades"]}


async def create_run(session: AsyncSession, cfg: StrategyConfig, *, split: str = "all", final: bool = False,
                     start: datetime | None = None, end: datetime | None = None,
                     created_by: str | None = None) -> BacktestRun:
    prior = int((await session.execute(select(func.count()).select_from(BacktestRun).where(
        BacktestRun.config_hash == cfg.config_hash, BacktestRun.split == "test",
        BacktestRun.status.in_(("queued", "running", "done"))))).scalar() or 0)
    guard_test_split(split, final=final, prior_test_runs=prior)
    sv = (await session.execute(select(StrategyVersion).where(StrategyVersion.strategy_id == cfg.strategy_id,
                                                              StrategyVersion.version == cfg.version))
          ).scalar_one_or_none()
    if sv is None:
        session.add(StrategyVersion(strategy_id=cfg.strategy_id, version=cfg.version, kind="research",
                                    config=cfg.to_dict(), config_hash=cfg.config_hash))
    run = BacktestRun(run_id=str(uuid.uuid4()), status="queued", strategy_id=cfg.strategy_id,
                      strategy_version=cfg.version, feature_schema_version=FEATURE_SCHEMA_VERSION,
                      config=cfg.to_dict(), config_hash=cfg.config_hash, seed=cfg.seed, git_commit=git_commit(),
                      assumptions=ASSUMPTIONS, split=split, period_start=start, period_end=end,
                      created_by=created_by)
    session.add(run)
    await session.flush()
    return run


async def execute_run(session: AsyncSession, run: BacktestRun, settings: Any) -> BacktestRun:
    cfg = StrategyConfig.from_dict(run.config)
    run.status, run.started_at = "running", datetime.now(timezone.utc)
    await session.commit()
    t0 = time.perf_counter()
    try:
        events, load_stats = await load_events(session, strategy_ids=cfg.entry.strategy_ids, start=run.period_start,
                                               end=run.period_end, max_events=settings.intel_backtest_max_events)
        if run.split in ("train", "validation", "test"):
            events = chrono_split(events, lambda e: e.time, embargo=timedelta(seconds=cfg.exit.max_hold_s))[run.split]
        run.dataset_version = dataset_version(events)
        run.n_events = len(events)
        out = await asyncio.wait_for(asyncio.to_thread(run_sync, events, cfg),
                                     timeout=settings.intel_backtest_timeout_seconds)
        trades = out["trades"]
        rows = []
        for t in trades:
            r = t.as_row()
            for k in ("entry_price", "exit_price", "size_usd", "gross_pnl_usd", "net_pnl_usd"):
                r[k] = None if r[k] is None else Decimal(str(r[k]))
            rows.append({**r, "run_pk": run.id})
        for i in range(0, len(rows), 500):
            session.add_all([BacktestTrade(**r) for r in rows[i:i + 500]])
        run.n_trades = sum(1 for t in trades if t.status == "filled")
        run.metrics = {**out["summary"], "load": load_stats}
        run.status = "done"
    except asyncio.TimeoutError:
        run.status, run.error = "failed", "timed out (INTEL_BACKTEST_TIMEOUT_SECONDS)"
    except Exception as e:     # recorded, never raised into the API
        log.exception("backtest %s failed", run.run_id)
        run.status, run.error = "failed", repr(e)[:300]
    run.finished_at = datetime.now(timezone.utc)
    run.duration_s = round(time.perf_counter() - t0, 3)
    await session.commit()
    return run


def submit(run_pk: int, settings: Any, session_factory: Any) -> asyncio.Task:
    """Run a queued backtest outside the request: one at a time (INTEL_BACKTEST_MAX_CONCURRENT), timed out."""
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(max(1, settings.intel_backtest_max_concurrent))

    async def go():
        async with _sem:
            async with session_factory() as session:
                run = await session.get(BacktestRun, run_pk)
                if run is not None and run.status == "queued":
                    await execute_run(session, run, settings)

    return asyncio.create_task(go(), name=f"backtest-{run_pk}")
