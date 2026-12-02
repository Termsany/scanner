"""Admin-only Smart Money Intelligence V2 research API (read-only). Same gate as /api/research: an admin session
with a second factor (app.api.live.check_password). Sirb's own trading wallets never appear in any answer.
Scores here are experimental and uncalibrated; outcomes are simulated or measured research outcomes.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.live import check_password
from app.config import get_settings
from app.db import get_session

router = APIRouter(prefix="/api/research/sm", tags=["research"], dependencies=[Depends(check_password)])
Session = Annotated[AsyncSession, Depends(get_session)]
Address = Annotated[str, Path(min_length=20, max_length=64, pattern=r"^[1-9A-HJ-NP-Za-km-z]{20,64}$|^0x[0-9a-fA-F]{40}$")]
ChainP = Annotated[Literal["solana", "ethereum", "base", "bsc"], Path()]
States = Literal["DISCOVERED", "OBSERVING", "CANDIDATE", "QUALIFIED", "TRUSTED", "DEGRADED", "SUSPENDED", "EXCLUDED"]
Horizon = Literal["1h", "6h", "24h", "72h", "7d"]
LABEL = {"experimental": True, "calibrated": False, "note": "experimental shadow research; not a probability"}


def _iso(v: Any) -> Any:
    return v.isoformat() if isinstance(v, datetime) else v


async def _own(session: AsyncSession) -> set[str]:
    from app.intel.sm.discovery import own_wallets

    return await own_wallets(session)


@router.get("/overview")
async def sm_overview(session: Session) -> dict[str, Any]:
    from app.intel.models import JobCheckpoint
    from app.intel.sm.models import (SmCluster, SmEdge, SmInsiderSignal, SmTokenScore, SmWallet, SmWalletEntry,
                                     SmWalletTx)

    s = get_settings()
    own = await _own(session)
    states = {st: n for st, n in (await session.execute(
        select(SmWallet.state, func.count()).where(SmWallet.address.not_in(own or ["-"]))
        .group_by(SmWallet.state))).all()}
    counts = {}
    for name, model in (("movements", SmWalletTx), ("edges", SmEdge), ("entries", SmWalletEntry),
                        ("token_scores", SmTokenScore), ("insider_signals", SmInsiderSignal)):
        counts[name] = (await session.execute(select(func.count()).select_from(model))).scalar() or 0
    last_cl = (await session.execute(select(func.max(SmCluster.as_of)))).scalar()
    n_cl = 0
    if last_cl is not None:
        n_cl = (await session.execute(select(func.count()).where(SmCluster.as_of == last_cl,
                                                                 SmCluster.cluster_key != "_uncertain"))).scalar()
    hb = await session.get(JobCheckpoint, "sm:engine")
    sources = {src: n for src, n in (await session.execute(
        select(SmWallet.first_source, func.count()).group_by(SmWallet.first_source))).all()}
    measured = (await session.execute(select(func.count()).select_from(SmWalletEntry).where(
        SmWalletEntry.signal_event_id.is_not(None)))).scalar() or 0
    return {**LABEL, "flags": {"intel_sm_enabled": s.intel_sm_enabled, "intel_sm_sync_enabled": s.intel_sm_sync_enabled,
                               "intel_sm_attribution_events": s.intel_sm_attribution_events},
            "lifecycle": states, "discovery_sources": sources, "counts": counts,
            "clusters_latest": {"as_of": _iso(last_cl), "clusters": n_cl},
            "entries_with_research_event": measured,
            "engine": {"heartbeat_at": _iso(hb.heartbeat_at) if hb else None,
                       "last": (hb.state or {}).get("last") if hb else None}}


@router.get("/wallets")
async def sm_wallets(session: Session, state: States | None = None,
                     sort: Literal["score", "confidence", "copyability", "recent"] = "score",
                     page: int = Query(1, ge=1, le=10_000), page_size: int = Query(50, ge=1, le=200)
                     ) -> dict[str, Any]:
    from app.intel.sm.models import SmWallet, SmWalletMetrics

    own = await _own(session)
    q = select(SmWallet).where(SmWallet.address.not_in(own or ["-"]))
    if state:
        q = q.where(SmWallet.state == state)
    col = {"score": SmWallet.last_score, "confidence": SmWallet.last_confidence,
           "copyability": SmWallet.last_score, "recent": SmWallet.last_evaluated_at}[sort]
    total = (await session.execute(select(func.count()).select_from(q.subquery()))).scalar() or 0
    ws = (await session.execute(q.order_by(col.desc().nulls_last(), SmWallet.id)
                                .offset((page - 1) * page_size).limit(page_size))).scalars().all()
    out = []
    for w in ws:
        m = (await session.execute(select(SmWalletMetrics).where(
            SmWalletMetrics.chain == w.chain, SmWalletMetrics.wallet == w.address)
            .order_by(SmWalletMetrics.as_of.desc()).limit(1))).scalar_one_or_none()
        mm = (m.metrics if m else None) or {}
        led = mm.get("ledger") or {}
        labels = ((w.classification or {}).get("labels") or [])
        out.append({"chain": w.chain, "address": w.address, "state": w.state, "state_since": _iso(w.state_since),
                    "first_observed_at": _iso(w.first_observed_at), "first_source": w.first_source,
                    "outcome_conditioned": w.outcome_conditioned, "first_eligible_at": _iso(w.first_eligible_at),
                    "score": w.last_score, "confidence": w.last_confidence,
                    "copyability": m.copyability if m else None, "closed_trades": m.n_closed if m else 0,
                    "realized_net_pnl_usd": mm.get("realized_net_pnl_usd"),
                    "unknown_cost_positions": mm.get("unknown_cost_positions"),
                    "open_positions": mm.get("open_positions"),
                    "realized_pnl_lamports": led.get("realized_pnl_native_lamports"),
                    "expectancy_pct": mm.get("expectancy_pct"), "win_rate": mm.get("win_rate"),
                    "labels": [{"label": x["label"], "confidence": x["confidence"]} for x in labels]})
    if sort == "copyability":
        out.sort(key=lambda x: -(x["copyability"] or -1))
    return {**LABEL, "total": total, "page": page, "page_size": page_size, "wallets": out}


@router.get("/wallets/{chain}/{address}")
async def sm_wallet(session: Session, chain: ChainP, address: Address) -> dict[str, Any]:
    from app.intel.sm.models import SmEdge, SmRegistryEvent, SmWallet, SmWalletMetrics

    if address in await _own(session):
        raise HTTPException(404, "not found")
    w = (await session.execute(select(SmWallet).where(SmWallet.chain == chain, SmWallet.address == address))
         ).scalar_one_or_none()
    if w is None:
        raise HTTPException(404, "not found")
    evs = (await session.execute(select(SmRegistryEvent).where(
        SmRegistryEvent.chain == chain, SmRegistryEvent.address == address).order_by(SmRegistryEvent.effective_at)
    )).scalars().all()
    ms = (await session.execute(select(SmWalletMetrics).where(
        SmWalletMetrics.chain == chain, SmWalletMetrics.wallet == address).order_by(SmWalletMetrics.as_of.desc())
        .limit(60))).scalars().all()
    edges = (await session.execute(select(SmEdge).where(SmEdge.chain == chain, (SmEdge.src == address) |
                                                        (SmEdge.dst == address)).limit(200))).scalars().all()
    latest = ms[0] if ms else None
    return {**LABEL, "chain": chain, "address": address, "state": w.state,
            "registry_events": [{"from": e.from_state, "to": e.to_state, "effective_at": _iso(e.effective_at),
                                 "evidence_until": _iso(e.evidence_until), "source": e.source, "reason": e.reason,
                                 "criteria_version": e.criteria_version} for e in evs],
            "history": [{"as_of": _iso(m.as_of), "score": m.score, "confidence": m.confidence,
                         "copyability": m.copyability, "closed_trades": m.n_closed} for m in reversed(ms)],
            "metrics": latest.metrics if latest else None, "dimensions": latest.dimensions if latest else None,
            "classification": latest.classification if latest else None,
            "edges": [{"src": e.src, "dst": e.dst, "kind": e.kind, "confidence": e.confidence,
                       "event_time": _iso(e.event_time), "available_at": _iso(e.available_at), "source": e.source,
                       "evidence": e.evidence} for e in edges]}


@router.get("/clusters")
async def sm_clusters(session: Session, limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
    from app.intel.sm.models import SmCluster

    last = (await session.execute(select(func.max(SmCluster.as_of)))).scalar()
    if last is None:
        return {**LABEL, "as_of": None, "clusters": [], "uncertain": []}
    rows = (await session.execute(select(SmCluster).where(SmCluster.as_of == last).order_by(
        SmCluster.size.desc()).limit(limit + 1))).scalars().all()
    own = await _own(session)
    cl = [{"cluster_key": r.cluster_key, "size": r.size, "confidence": r.confidence,
           "members": [m for m in r.members if m not in own], "evidence": r.evidence, "change": r.change}
          for r in rows if r.cluster_key != "_uncertain"]
    unc = next(((r.evidence or {}).get("uncertain", []) for r in rows if r.cluster_key == "_uncertain"), [])
    return {**LABEL, "as_of": _iso(last), "clusters": cl[:limit],
            "uncertain": [u for u in unc if u["a"] not in own and u["b"] not in own][:200],
            "note": "a cluster means probably related wallets, with evidence; it does not identify a person "
                    "and is not by itself evidence of wrongdoing"}


@router.get("/copy-latency")
async def sm_copy_latency(session: Session, state: States | None = "QUALIFIED") -> dict[str, Any]:
    from app.intel.sm.models import SmWallet, SmWalletMetrics

    q = select(SmWallet.chain, SmWallet.address)
    if state:
        q = q.where(SmWallet.state == state)
    ws = (await session.execute(q.limit(500))).all()
    agg: dict[int, dict[str, float]] = {}
    for chain, addr in ws:
        m = (await session.execute(select(SmWalletMetrics.metrics).where(
            SmWalletMetrics.chain == chain, SmWalletMetrics.wallet == addr).order_by(SmWalletMetrics.as_of.desc())
            .limit(1))).scalar()
        for pt in ((m or {}).get("copy") or {}).get("curve") or []:
            a = agg.setdefault(pt["delay_s"], {"n": 0, "sum": 0.0, "unavailable": 0, "wallets": 0})
            a["unavailable"] += pt["unavailable"]
            if pt["mean_pct"] is not None:
                a["n"] += pt["n"]
                a["sum"] += pt["mean_pct"] * pt["n"]
                a["wallets"] += 1
    curve = [{"delay_s": d, "entries": int(a["n"]), "wallets": int(a["wallets"]), "unavailable": int(a["unavailable"]),
              "mean_pct": round(a["sum"] / a["n"], 4) if a["n"] else None} for d, a in sorted(agg.items())]
    return {**LABEL, "simulated": True, "state": state, "curve": curve,
            "note": "a delay is unavailable when the price data cannot resolve it (never interpolated)"}


@router.get("/tokens")
async def sm_tokens(session: Session, limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
    from app.intel.sm.models import SmTokenScore

    rows = (await session.execute(select(SmTokenScore).order_by(SmTokenScore.observed_at.desc()).limit(limit))
            ).scalars().all()
    return {**LABEL, "shadow": True, "rows": [
        {"chain": r.chain, "token": r.token_address, "observed_at": _iso(r.observed_at), "v1_points": r.v1_points,
         "v1_hits": r.v1_hits, "v2_score": r.v2_score, "components": (r.components or {}).get("components"),
         "independent_buyers": (r.accumulation or {}).get("independent_buyers"),
         "qualified_buyers": (r.accumulation or {}).get("qualified_buyers"),
         "net_flow_usd": (r.accumulation or {}).get("net_flow_usd")} for r in rows]}


@router.get("/validation")
async def sm_validation(session: Session, horizon: Horizon = "24h") -> dict[str, Any]:
    from datetime import timedelta

    from app.intel.sm.validate import evaluate, load

    hs = {"1h": 1, "6h": 6, "24h": 24, "72h": 72, "7d": 168}[horizon]
    entries, cands = await load(session, horizon=horizon)
    own = await _own(session)
    entries = [e for e in entries if e["wallet"] not in own]
    rep = evaluate(entries, cands, horizon, timedelta(hours=hs))
    return {**LABEL, "simulated_or_measured": "measured research outcomes, before copy costs unless stated",
            **rep}
