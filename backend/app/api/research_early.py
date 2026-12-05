"""Admin-only Early Discovery and Anti-Manipulation research API (read-only). Same gate as /api/research: an admin
session with a second factor (app.api.live.check_password). Scores are experimental and uncalibrated; outcomes are
measured research outcomes; manipulation indicators are evidence, never verdicts. Sirb's own wallets never appear.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.live import check_password
from app.config import get_settings
from app.db import get_session

router = APIRouter(prefix="/api/research/early", tags=["research"], dependencies=[Depends(check_password)])
Session = Annotated[AsyncSession, Depends(get_session)]
Address = Annotated[str, Path(min_length=20, max_length=64, pattern=r"^[1-9A-HJ-NP-Za-km-z]{20,64}$|^0x[0-9a-fA-F]{40}$")]
ChainP = Annotated[Literal["solana", "ethereum", "base", "bsc"], Path()]
Hours = Annotated[int, Query(ge=1, le=24 * 30)]
Horizon = Literal["1h", "6h", "24h", "72h", "7d"]
LABEL = {"experimental": True, "calibrated": False,
         "note": "experimental shadow research; scores are not probabilities and indicators are not verdicts"}


def _iso(v: Any) -> Any:
    return v.isoformat() if isinstance(v, datetime) else v


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _own(session: AsyncSession) -> set[str]:
    from app.intel.sm.discovery import own_wallets

    return await own_wallets(session)


def _row(r: Any) -> dict[str, Any]:
    vol = (((r.risk or {}).get("summary") or {}).get("volume") or {})
    conc = (((r.risk or {}).get("summary") or {}).get("concentration") or {})
    fb = r.first_buyers or {}
    return {"chain": r.chain, "token_address": r.token_address, "as_of": _iso(r.as_of),
            "first_detected_at": _iso(r.first_detected_at), "lifecycle": r.lifecycle, "early_score": r.early_score,
            "data_confidence": (r.early_components or {}).get("data_confidence"),
            "risk_score": r.risk_score, "risk_confidence": r.risk_confidence, "sm_v2_score": r.sm_v2_score,
            "decision": r.decision, "reasons": r.reasons,
            "gross_volume_lamports": vol.get("gross_lamports"),
            "organic_volume_lamports": vol.get("organic_estimate_lamports"),
            "organic_range_lamports": vol.get("organic_range_lamports"),
            "raw_buyers": (fb.get("independent") or {}).get("wallets"),
            "independent_buyers": (fb.get("independent") or {}).get("entities"),
            "smart_first_buyers": (fb.get("smart_money") or {}).get("eligible_wallets"),
            "top_entity_supply_share": conc.get("top_entity_share"),
            "deployer_reputation": (r.deployer or {}).get("reputation"),
            "deployer_risk": (r.deployer or {}).get("risk"), "version": r.version}


@router.get("/overview")
async def early_overview(session: Session) -> dict[str, Any]:
    from app.intel.early.models import (EdDeployerSnapshot, EdEvent, EdLaunch, EdManipulation, EdStreamGap, EdTick,
                                        EdTickBar, EdTokenScore)
    from app.intel.models import JobCheckpoint

    s = get_settings()
    counts = {}
    for name, model in (("events", EdEvent), ("ticks", EdTick), ("tick_bars", EdTickBar), ("launches", EdLaunch),
                        ("token_scores", EdTokenScore), ("indicators", EdManipulation),
                        ("deployer_snapshots", EdDeployerSnapshot), ("gaps", EdStreamGap)):
        counts[name] = (await session.execute(select(func.count()).select_from(model))).scalar() or 0
    since = _now() - timedelta(hours=24)
    kinds = {k: n for k, n in (await session.execute(select(EdEvent.kind, func.count()).where(
        EdEvent.detected_at >= since).group_by(EdEvent.kind))).all()}
    decisions = {k: n for k, n in (await session.execute(select(EdTokenScore.decision, func.count()).where(
        EdTokenScore.as_of >= since).group_by(EdTokenScore.decision))).all()}
    lifecycle = {k: n for k, n in (await session.execute(select(EdTokenScore.lifecycle, func.count()).where(
        EdTokenScore.as_of >= since).group_by(EdTokenScore.lifecycle))).all()}
    gaps = [{"source": g.source, "reason": g.reason, "started_at": _iso(g.started_at), "ended_at": _iso(g.ended_at),
             "detail": g.detail} for g in (await session.execute(select(EdStreamGap).where(
                 (EdStreamGap.ended_at.is_(None)) | (EdStreamGap.started_at >= since))
                 .order_by(EdStreamGap.started_at.desc()).limit(50))).scalars().all()]
    hb = await session.get(JobCheckpoint, "early:engine")
    ing = await session.get(JobCheckpoint, "early:ingest")
    return {**LABEL, "flags": {"intel_discovery_enabled": s.intel_discovery_enabled,
                               "intel_early_enabled": s.intel_early_enabled},
            "counts": counts, "events_24h": kinds, "decisions_24h": decisions, "lifecycle_24h": lifecycle,
            "provider_health": {"tap": (ing.state if ing else None), "recent_gaps": gaps},
            "engine": {"heartbeat_at": _iso(hb.heartbeat_at) if hb else None,
                       "last": (hb.state or {}).get("last") if hb else None}}


@router.get("/tokens")
async def early_tokens(session: Session, decision: Literal["signal", "rejected"] | None = None,
                       sort: Literal["recent", "early_score", "risk"] = "recent", hours: Hours = 24,
                       page: int = Query(1, ge=1, le=10_000), page_size: int = Query(50, ge=1, le=200)
                       ) -> dict[str, Any]:
    from app.intel.early.models import EdTokenScore as S

    q = select(S).where(S.as_of >= _now() - timedelta(hours=hours))
    if decision:
        q = q.where(S.decision == decision)
    col = {"recent": S.as_of, "early_score": S.early_score, "risk": S.risk_score}[sort]
    total = (await session.execute(select(func.count()).select_from(q.subquery()))).scalar() or 0
    rows = (await session.execute(q.order_by(col.desc().nulls_last(), S.id.desc())
                                  .offset((page - 1) * page_size).limit(page_size))).scalars().all()
    return {**LABEL, "total": total, "page": page, "page_size": page_size, "tokens": [_row(r) for r in rows]}


@router.get("/tokens/{chain}/{address}")
async def early_token(session: Session, chain: ChainP, address: Address) -> dict[str, Any]:
    from app.intel.early.models import EdLaunch, EdLifecycleEvent, EdManipulation, EdTokenScore as S

    scores = (await session.execute(select(S).where(S.chain == chain, S.token_address == address)
                                    .order_by(S.as_of.desc()).limit(50))).scalars().all()
    if not scores:
        raise HTTPException(404, "not found")
    own = await _own(session)
    last = scores[0]
    ln = (await session.execute(select(EdLaunch).where(EdLaunch.chain == chain, EdLaunch.token_address == address))
          ).scalar_one_or_none()
    inds = (await session.execute(select(EdManipulation).where(EdManipulation.chain == chain,
                                                               EdManipulation.token_address == address)
                                  .order_by(EdManipulation.observed_at.desc()).limit(100))).scalars().all()
    lc = (await session.execute(select(EdLifecycleEvent).where(EdLifecycleEvent.chain == chain,
                                                               EdLifecycleEvent.token_address == address)
                                .order_by(EdLifecycleEvent.effective_at))).scalars().all()
    fb = dict(last.first_buyers or {})
    sm = dict(fb.get("smart_money") or {})
    if sm.get("wallets"):
        sm["wallets"] = [w for w in sm["wallets"] if w not in own]
        fb["smart_money"] = sm
    return {**LABEL, "latest": {**_row(last), "early_components": last.early_components, "risk": last.risk,
                                "first_buyers": fb, "deployer": last.deployer,
                                "features": last.features},
            "history": [_row(r) for r in scores],
            "launch": None if ln is None else {
                "deployer": None if ln.deployer in own else ln.deployer, "created_at": _iso(ln.created_at),
                "created_time_source": ln.created_time_source, "graduated_at": _iso(ln.graduated_at),
                "max_progress": ln.max_progress, "dev_sold_at": _iso(ln.dev_sold_at),
                "liquidity_removed_at": _iso(ln.liquidity_removed_at), "outcome": ln.outcome,
                "outcome_known_at": _iso(ln.outcome_known_at)},
            "indicators": [{"kind": i.kind, "status": i.status, "severity": i.severity, "confidence": i.confidence,
                            "coverage": i.coverage, "observed_at": _iso(i.observed_at), "explanation": i.explanation,
                            "evidence": i.evidence, "version": i.version} for i in inds],
            "lifecycle": [{"from": e.from_state, "to": e.to_state, "at": _iso(e.effective_at),
                           "confidence": e.confidence, "evidence": e.evidence} for e in lc]}


@router.get("/manipulation")
async def early_manipulation(session: Session, hours: Hours = 24,
                             status: Literal["observed", "inferred"] | None = None) -> dict[str, Any]:
    from app.intel.early.models import EdManipulation as M

    since = _now() - timedelta(hours=hours)
    q = select(M.kind, M.status, M.severity, func.count()).where(M.observed_at >= since)
    if status:
        q = q.where(M.status == status)
    summary = [{"kind": k, "status": st, "severity": sv, "n": n}
               for k, st, sv, n in (await session.execute(q.group_by(M.kind, M.status, M.severity))).all()]
    rq = select(M).where(M.observed_at >= since)
    if status:
        rq = rq.where(M.status == status)
    recent = (await session.execute(rq.order_by(M.observed_at.desc()).limit(100))).scalars().all()
    return {**LABEL, "since": since.isoformat(), "summary": summary,
            "recent": [{"chain": i.chain, "token_address": i.token_address, "kind": i.kind, "status": i.status,
                        "severity": i.severity, "confidence": i.confidence, "coverage": i.coverage,
                        "observed_at": _iso(i.observed_at), "explanation": i.explanation} for i in recent]}


@router.get("/deployers")
async def early_deployers(session: Session, sort: Literal["risk", "reputation", "launches"] = "risk",
                          page_size: int = Query(50, ge=1, le=200)) -> dict[str, Any]:
    from app.intel.early.models import EdDeployerSnapshot as D

    own = await _own(session)
    col = {"risk": D.risk, "reputation": D.reputation, "launches": D.n_launches}[sort]
    rows = (await session.execute(select(D).where(D.deployer.not_in(own or ["-"]))
                                  .order_by(col.desc().nulls_last(), D.as_of.desc()).limit(page_size))).scalars().all()
    return {**LABEL, "point_in_time": "each snapshot uses only launches whose outcome was known at as_of",
            "deployers": [{"chain": d.chain, "deployer": d.deployer, "as_of": _iso(d.as_of), "launches": d.n_launches,
                           "known_outcomes": d.n_known_outcomes, "reputation": d.reputation, "risk": d.risk,
                           "confidence": d.confidence, "evidence": d.evidence, "version": d.version} for d in rows]}


@router.get("/latency")
async def early_latency(session: Session, hours: Hours = 24) -> dict[str, Any]:
    from app.intel.early.latency import report

    return {**LABEL, **(await report(session, _now() - timedelta(hours=hours)))}


@router.get("/ticks")
async def early_ticks(session: Session, hours: Hours = 24) -> dict[str, Any]:
    from app.intel.early.ticks import coverage

    s = get_settings()
    return {**LABEL, **(await coverage(session, _now() - timedelta(hours=hours))),
            "retention": {"raw_ticks_hours": s.intel_tick_retention_hours,
                          "bars_days": s.intel_tick_bar_retention_days, "max_ticks_per_minute": s.intel_tick_max_per_minute},
            "note": "observed swap / state prices, not executable quotes; ts is the receive time (~1 s)"}


@router.get("/validation")
async def early_validation(session: Session, horizon: Horizon = "24h", days: int = Query(30, ge=1, le=365)
                           ) -> dict[str, Any]:
    from app.intel.early.validate import copy_resolution, discovery_leads, evaluate, load

    hs = {"1h": 1, "6h": 6, "24h": 24, "72h": 72, "7d": 168}[horizon]
    since = _now() - timedelta(days=days)
    rows = await load(session, since=since, horizon=horizon)
    rep = evaluate(rows, horizon, timedelta(hours=hs), leads=await discovery_leads(session, since),
                   copy_stats=await copy_resolution(session),
                   min_score=float(get_settings().intel_early_signal_min_score))
    return {**LABEL, "simulated_or_measured": "measured research outcomes (shadow); nothing was traded", **rep}


@router.get("/db")
async def early_db(session: Session) -> dict[str, Any]:
    """Research database health: engine step timings and the research pool's limits."""
    from app.intel.models import JobCheckpoint

    s = get_settings()
    out = {}
    for job in ("early:engine", "sm:engine"):
        hb = await session.get(JobCheckpoint, job)
        last = ((hb.state or {}).get("last") or {}) if hb else {}
        out[job] = {"heartbeat_at": _iso(hb.heartbeat_at) if hb else None, "step_seconds": last.get("_timing_s")}
    return {**LABEL, "engines": out,
            "research_pool": {"size": s.intel_db_pool_size, "statement_timeout_ms": s.intel_db_statement_timeout_ms,
                              "lock_timeout_ms": s.intel_db_lock_timeout_ms, "batch_rows": s.intel_batch_rows,
                              "offload": s.intel_offload},
            "benchmarks": "docs/intelligence/PERFORMANCE_OPTIMIZATION.md"}
