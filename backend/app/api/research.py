"""Admin-only research API (Intelligence V2). Same gate as every admin endpoint: an admin session signed in
with a second factor (ADMIN_REQUIRE_2FA), see app.api.live.check_password. Read-only except creating backtests,
which are simulations queued outside the request (bounded: one at a time, timed out, capped input).

Nothing here can reach a trading executor: the router imports no live/paper module.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.live import check_password
from app.config import get_settings
from app.db import SessionLocal, get_session
from app.intel.backtest import StrategyConfig
from app.intel.models import BacktestRun, BacktestTrade, SignalEvent, State, StrategyVersion
from app.intel.shadow import SHADOW_SCORERS
from app.intel.stats import TestSetLocked
from app.risk import StrictIn

router = APIRouter(prefix="/api/research", tags=["research"], dependencies=[Depends(check_password)])
Session = Annotated[AsyncSession, Depends(get_session)]
Horizon = Literal["1m", "5m", "15m", "30m", "1h", "6h", "24h", "72h", "7d"]
Target = Literal[10, 20, 30, 50, 100]
Stop = Literal[5, 10, 15, 20]


def _iso(v: Any) -> Any:
    return v.isoformat() if isinstance(v, datetime) else v


@router.get("/health")
async def research_health(session: Session) -> dict[str, Any]:
    from app.intel.monitoring import health

    return await health(session, get_settings())


@router.get("/pipeline")
async def research_pipeline(session: Session) -> dict[str, Any]:
    """The research hand-over as it runs (not a benchmark): the scanner publisher's own metrics, the worker's
    heartbeat, stream depth and age, gaps, drops, throttling, and the alerts of the last 24 h."""
    from app.intel.monitoring import pipeline

    return await pipeline(session, get_settings())


SNAPSHOT_MAX_BYTES = 8 * 1024 * 1024


@router.get("/snapshot")
async def research_snapshot() -> dict[str, Any]:
    """The research host's latest snapshot (V1 vs Alpha V2 shadow paper portfolios, open positions, trades, V2
    decisions), served as written. The research DB is isolated: this reads a file, never that database."""
    import json
    import time
    from pathlib import Path

    s = get_settings()
    p = Path(s.research_snapshot_path)
    try:
        st = p.stat()
        if st.st_size > SNAPSHOT_MAX_BYTES:
            return {"available": False, "reason": f"snapshot too large ({st.st_size} bytes)"}
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"available": False, "reason": "no snapshot yet (the research host writes one every 15 minutes)"}
    except (OSError, ValueError) as e:
        return {"available": False, "reason": f"snapshot unreadable: {type(e).__name__}"}
    age = max(time.time() - st.st_mtime, 0.0)
    return {"available": True, "age_s": round(age, 1), "stale": age > s.research_snapshot_stale_s, "snapshot": data}


@router.get("/coverage")
async def research_coverage(session: Session) -> dict[str, Any]:
    from app.intel.backfill import coverage_report

    return await coverage_report(session)


@router.get("/baseline")
async def research_baseline(session: Session, horizon: Horizon = "24h", target: Target = 50, stop: Stop = 20,
                            include_legacy: bool = False) -> dict[str, Any]:
    from app.intel.report import baseline_report

    return await baseline_report(session, horizon=horizon, target=target, stop=stop, include_legacy=include_legacy)


@router.get("/features")
async def research_features(session: Session, horizon: Horizon = "24h") -> dict[str, Any]:
    from app.intel.report import load_rows
    from app.intel.research import research_pack

    rows = await load_rows(session, ("v1_baseline", "v1_research"), limit=50_000)
    return research_pack(rows, horizon)


@router.get("/events")
async def research_events(session: Session, strategy: str | None = Query(None, max_length=48),
                          state: Literal[State.DISCOVERED, State.EVALUATED, State.REJECTED, State.SIGNALLED,
                                         State.TRACKING, State.COMPLETED, State.EXPIRED,
                                         State.DATA_UNAVAILABLE] | None = None,
                          page: int = Query(1, ge=1, le=10_000), page_size: int = Query(50, ge=1, le=200)
                          ) -> dict[str, Any]:
    q = select(SignalEvent)
    if strategy:
        q = q.where(SignalEvent.strategy_id == strategy)
    if state:
        q = q.where(SignalEvent.state == state)
    total = (await session.execute(select(func.count()).select_from(q.subquery()))).scalar() or 0
    rows = (await session.execute(q.order_by(SignalEvent.signal_time.desc())
                                  .offset((page - 1) * page_size).limit(page_size))).scalars().all()
    return {"total": total, "items": [{
        "id": e.id, "strategy_id": e.strategy_id, "version": e.strategy_version, "mode": e.mode,
        "decision": e.decision, "state": e.state, "chain": e.chain, "token_address": e.token_address,
        "symbol": e.symbol, "score": e.score, "signal_time": _iso(e.signal_time),
        "entry_price_usd": None if e.entry_price_usd is None else str(e.entry_price_usd),
        "sample_weight": e.sample_weight} for e in rows]}


@router.get("/strategies")
async def research_strategies(session: Session) -> dict[str, Any]:
    rows = (await session.execute(select(StrategyVersion).order_by(StrategyVersion.created_at.desc()).limit(200)))\
        .scalars().all()
    return {"baseline": {"strategy_id": "v1_baseline", "description": "live V1 Alpha Score >= LIVE_SIGNAL_MIN_SCORE",
                         "default_config": StrategyConfig().to_dict()},
            "shadow": [{"strategy_id": s.strategy_id, "version": s.version, "threshold": s.threshold,
                        "description": s.description} for s in SHADOW_SCORERS],
            "versions": [{"strategy_id": r.strategy_id, "version": r.version, "kind": r.kind,
                          "config_hash": r.config_hash, "created_at": _iso(r.created_at)} for r in rows]}


# ---- backtests (simulated) --------------------------------------------------------------------------------------
class EntryIn(StrictIn):
    strategy_ids: list[Literal["v1_baseline", "v1_research", "v1_research_legacy", "shadow:v1_strict_security",
                               "shadow:momentum_liquidity"]] = Field(default_factory=lambda: ["v1_baseline"],
                                                                     min_length=1, max_length=5)
    min_score: float = Field(75.0, ge=0, le=100)
    max_score: float = Field(100.0, ge=0, le=100)
    min_liquidity_usd: float | None = Field(None, ge=0, le=1e12)
    max_token_age_minutes: float | None = Field(None, ge=0, le=1e7)
    chains: list[Literal["solana", "ethereum", "base", "bsc"]] | None = None
    require_security: bool = False


class ExitIn(StrictIn):
    tp_pct: float | None = Field(50.0, gt=0, le=10_000)
    sl_pct: float | None = Field(20.0, gt=0, lt=100)
    trail_pct: float | None = Field(None, gt=0, lt=100)
    trail_from_pct: float = Field(0.0, ge=0, le=10_000)
    max_hold_s: float = Field(86_400.0, gt=0, le=7 * 86_400)


class PortfolioIn(StrictIn):
    size_usd: float = Field(100.0, gt=0, le=1e6)
    starting_equity_usd: float = Field(1_000.0, gt=0, le=1e9)
    max_positions: int = Field(5, ge=1, le=1_000)
    max_exposure_usd: float = Field(500.0, gt=0, le=1e9)
    max_daily_loss_usd: float = Field(100.0, gt=0, le=1e9)
    duplicate_window_s: float = Field(21_600.0, ge=0, le=30 * 86_400)


class ExecutionIn(StrictIn):
    latency_s: float = Field(2.0, ge=0, le=3_600)
    entry_delay_s: float = Field(3.0, ge=0, le=3_600)
    exit_delay_s: float = Field(3.0, ge=0, le=3_600)
    dex_fee_bps: float = Field(25.0, ge=0, le=2_000)
    priority_fee_usd: float = Field(0.01, ge=0, le=1_000)
    slippage_bps: float = Field(100.0, ge=0, le=5_000)
    impact_coeff: float = Field(1.0, ge=0, le=100)
    max_liquidity_frac: float = Field(0.02, gt=0, le=1)
    fail_rate: float = Field(0.03, ge=0, lt=1)
    apply_taxes: bool = True
    fill_window_s: float = Field(300.0, gt=0, le=86_400)


class BacktestIn(StrictIn):
    strategy_id: str = Field("v1_baseline", pattern=r"^[a-z0-9_:.-]{1,48}$")
    version: str = Field("1.0.0", pattern=r"^[0-9A-Za-z.+-]{1,16}$")
    entry: EntryIn = Field(default_factory=EntryIn)
    exit: ExitIn = Field(default_factory=ExitIn)
    portfolio: PortfolioIn = Field(default_factory=PortfolioIn)
    execution: ExecutionIn = Field(default_factory=ExecutionIn)
    seed: int = Field(42, ge=0, le=2**31 - 1)
    split: Literal["all", "train", "validation", "test"] = "all"
    final: bool = False                    # required (once per config) to touch the test split
    start: datetime | None = None
    end: datetime | None = None


def _run_out(r: BacktestRun) -> dict[str, Any]:
    return {"run_id": r.run_id, "status": r.status, "simulated": True, "strategy_id": r.strategy_id,
            "strategy_version": r.strategy_version, "feature_schema_version": r.feature_schema_version,
            "dataset_version": r.dataset_version, "config_hash": r.config_hash, "seed": r.seed,
            "git_commit": r.git_commit, "split": r.split, "n_events": r.n_events, "n_trades": r.n_trades,
            "error": r.error, "created_at": _iso(r.created_at), "duration_s": r.duration_s}


@router.post("/backtests", status_code=202)
async def create_backtest(body: BacktestIn, session: Session) -> dict[str, Any]:
    from app.intel.runner import create_run, submit

    d = body.model_dump(exclude={"split", "final", "start", "end"})
    cfg = StrategyConfig.from_dict(d)
    try:
        run = await create_run(session, cfg, split=body.split, final=body.final, start=body.start, end=body.end,
                               created_by="admin")
    except TestSetLocked as e:
        raise HTTPException(409, str(e)) from None
    await session.commit()
    submit(run.id, get_settings(), SessionLocal)
    return _run_out(run)


@router.get("/backtests")
async def list_backtests(session: Session, limit: int = Query(50, ge=1, le=200)) -> dict[str, Any]:
    rows = (await session.execute(select(BacktestRun).order_by(BacktestRun.created_at.desc()).limit(limit)))\
        .scalars().all()
    return {"items": [_run_out(r) for r in rows]}


@router.get("/backtests/{run_id}")
async def get_backtest(run_id: str, session: Session, trades: int = Query(200, ge=0, le=2_000)) -> dict[str, Any]:
    if len(run_id) > 40:
        raise HTTPException(404, "not found")
    r = (await session.execute(select(BacktestRun).where(BacktestRun.run_id == run_id))).scalar_one_or_none()
    if r is None:
        raise HTTPException(404, "not found")
    rows = (await session.execute(select(BacktestTrade).where(BacktestTrade.run_pk == r.id)
                                  .order_by(BacktestTrade.seq).limit(trades))).scalars().all()
    return {**_run_out(r), "config": r.config, "assumptions": r.assumptions, "metrics": r.metrics,
            "trades": [{"seq": t.seq, "chain": t.chain, "token_address": t.token_address,
                        "signal_time": _iso(t.signal_time), "entry_time": _iso(t.entry_time),
                        "exit_time": _iso(t.exit_time), "entry_price": str(t.entry_price) if t.entry_price else None,
                        "exit_price": str(t.exit_price) if t.exit_price is not None else None,
                        "size_usd": str(t.size_usd), "filled_frac": t.filled_frac,
                        "gross_pnl_usd": str(t.gross_pnl_usd) if t.gross_pnl_usd is not None else None,
                        "net_pnl_usd": str(t.net_pnl_usd) if t.net_pnl_usd is not None else None,
                        "status": t.status, "exit_reason": t.exit_reason, "costs": t.costs} for t in rows]}
