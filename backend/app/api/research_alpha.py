"""Admin-only Entry Timing and Alpha Scoring V2 research API (read-only). Same gate as /api/research: an admin session
with a second factor (app.api.live.check_password). Every result is EXPERIMENTAL and SIMULATED (shadow research):
scores are heuristic rankings, not probabilities; data confidence is evidence quality, not a chance of profit;
execution feasibility is an estimate, never a confirmed execution. Nothing here can reach a trading executor: this
router imports no live / paper / trading module.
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

router = APIRouter(prefix="/api/research/alpha", tags=["research"], dependencies=[Depends(check_password)])
Session = Annotated[AsyncSession, Depends(get_session)]
Address = Annotated[str, Path(min_length=20, max_length=64, pattern=r"^[1-9A-HJ-NP-Za-km-z]{20,64}$|^0x[0-9a-fA-F]{40}$")]
ChainP = Annotated[Literal["solana", "ethereum", "base", "bsc"], Path()]
Hours = Annotated[int, Query(ge=1, le=24 * 30)]
Horizon = Literal["1h", "6h", "24h", "72h", "7d"]
LABEL = {"experimental": True, "simulated": True, "calibrated": False, "live_execution": False,
         "note": "EXPERIMENTAL, SIMULATED shadow research. Scores are heuristic rankings, not probabilities; data "
                 "confidence is evidence quality, not a chance of profit; execution is estimated, never confirmed."}
Decision = Literal["REJECTED_SECURITY", "REJECTED_MANIPULATION", "REJECTED_LIQUIDITY", "REJECTED_EXECUTION",
                   "REJECTED_LATE_ENTRY", "REJECTED_LOW_OPPORTUNITY", "INSUFFICIENT_DATA", "WATCH",
                   "WAIT_FOR_CONFIRMATION", "SHADOW_ENTRY_CANDIDATE"]
QUALITY_KINDS = ("transport_gap", "producer_dropped", "dead_letter", "research_throttled", "alpha_v2_eval_error",
                 "coverage_gap", "lookahead_blocked", "provider_error", "rate_limited", "capture_dropped")


def _iso(v: Any) -> Any:
    return v.isoformat() if isinstance(v, datetime) else v


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _f(v: Any) -> Any:
    return None if v is None else float(v)


def _row(e: Any) -> dict[str, Any]:
    return {"id": e.id, "chain": e.chain, "token_address": e.token_address, "as_of": _iso(e.as_of),
            "decision": e.decision, "phase": e.phase, "phase_confidence": e.phase_confidence, "regime": e.regime,
            "opportunity_score": e.opportunity_score, "smart_money_score": e.smart_money_score,
            "entry_score": e.entry_score, "entry_class": e.entry_class,
            "liquidity_execution_score": e.liquidity_execution_score, "execution_status": e.execution_status,
            "risk_score": e.risk_score, "data_confidence": e.data_confidence, "freshness_state": e.freshness_state,
            "extension_score": e.extension_score, "v1_score": e.v1_score, "early_score": e.early_score,
            "round_trip_cost_pct": e.round_trip_cost_pct, "price_usd": _f(e.price_usd),
            "liquidity_usd": _f(e.liquidity_usd), "reason_codes": e.reason_codes, "config_hash": e.config_hash,
            "signal_id": e.signal_id, "tracked": e.population_event_id is not None}


async def _own(session: AsyncSession) -> set[str]:
    from app.intel.sm.discovery import own_wallets

    return await own_wallets(session)


@router.get("/overview")
async def alpha_overview(session: Session) -> dict[str, Any]:
    from app.intel.alpha import VERSIONS
    from app.intel.alpha import config as C
    from app.intel.alpha.models import Av2Config, Av2Evaluation as E, Av2Regime, Av2Episode
    from app.intel.models import DataQualityEvent, JobCheckpoint

    s = get_settings()
    since = _now() - timedelta(hours=24)
    try:
        cfg = C.get(str(s.intel_alpha_v2_config), position_sol=float(s.intel_alpha_v2_position_sol),
                    position_usd=float(s.intel_alpha_v2_position_usd))
        cfg_out: dict[str, Any] = {k: cfg[k] for k in ("id", "version", "label", "effective_from", "hash")}
    except (KeyError, ValueError) as e:
        cfg_out = {"error": str(e)}
    decisions = {k: n for k, n in (await session.execute(select(E.decision, func.count()).where(
        E.as_of >= since).group_by(E.decision))).all()}
    phases = {k: n for k, n in (await session.execute(select(E.phase, func.count()).where(
        E.as_of >= since).group_by(E.phase))).all()}
    freshness = {k: n for k, n in (await session.execute(select(E.freshness_state, func.count()).where(
        E.as_of >= since).group_by(E.freshness_state))).all()}
    signals = {k: n for k, n in (await session.execute(select(Av2Episode.status, func.count())
                                                       .group_by(Av2Episode.status))).all()}
    regimes = []
    for ch in ("solana", "ethereum", "base", "bsc"):
        r = (await session.execute(select(Av2Regime).where(Av2Regime.chain == ch).order_by(
            Av2Regime.bucket_start.desc()).limit(1))).scalar_one_or_none()
        if r is not None:
            regimes.append({"chain": ch, "regime": r.regime, "confidence": r.confidence,
                            "bucket_start": _iso(r.bucket_start), "missing": r.missing, "version": r.version})
    n_eval = (await session.execute(select(func.count()).select_from(E).where(E.as_of >= since))).scalar() or 0
    low_conf = (await session.execute(select(func.count()).select_from(E).where(
        E.as_of >= since, E.data_confidence < 0.5))).scalar() or 0
    quality = {k: int(n or 0) for k, n in (await session.execute(select(DataQualityEvent.kind,
                                                                        func.sum(DataQualityEvent.count)).where(
        DataQualityEvent.observed_at >= since, DataQualityEvent.kind.in_(QUALITY_KINDS))
        .group_by(DataQualityEvent.kind))).all()}
    hb = await session.get(JobCheckpoint, "alpha_v2:engine")
    wk = await session.get(JobCheckpoint, "worker:research")
    wst = (wk.state or {}) if wk else {}
    warnings = []
    if n_eval and low_conf / n_eval > 0.5:
        warnings.append(f"{low_conf} of {n_eval} evaluations in 24 h have data confidence below 0.5")
    for k, n in quality.items():
        warnings.append(f"{k}: {n} in 24 h")
    from app.intel.worker import flag_warnings

    warnings += flag_warnings(s)
    if wk is None or wk.heartbeat_at is None:
        warnings.append("no research worker heartbeat recorded")
    elif (_now() - wk.heartbeat_at.replace(tzinfo=wk.heartbeat_at.tzinfo or timezone.utc)).total_seconds() > 600:
        warnings.append("research worker heartbeat older than 10 minutes")
    n_cfg = (await session.execute(select(func.count()).select_from(Av2Config))).scalar() or 0
    return {**LABEL, "flags": {"intel_alpha_v2_enabled": s.intel_alpha_v2_enabled,
                               "intel_early_enabled": s.intel_early_enabled, "intel_sm_enabled": s.intel_sm_enabled,
                               "intel_capture_enabled": s.intel_capture_enabled,
                               "intel_outcomes_enabled": s.intel_outcomes_enabled},
            "config": cfg_out, "configs_used": n_cfg, "versions": VERSIONS,
            "evaluations_24h": n_eval, "decisions_24h": decisions, "phases_24h": phases,
            "freshness_24h": freshness, "signals": signals, "regimes": regimes,
            "engine": {"heartbeat_at": _iso(hb.heartbeat_at) if hb else None,
                       "last": (hb.state or {}).get("last") if hb else None},
            "worker": {"heartbeat_at": _iso(wk.heartbeat_at) if wk else None,
                       **{k: wst.get(k) for k in ("consumer", "paused", "throttled", "db_ping_ms", "backlog",
                                                  "rss_mb", "cpu_s", "streams", "jobs", "flag_warnings")}},
            "data_quality_24h": quality, "warnings": warnings}


@router.get("/evaluations")
async def alpha_evaluations(session: Session, decision: Decision | None = None,
                            chain: Literal["solana", "ethereum", "base", "bsc"] | None = None, hours: Hours = 24,
                            sort: Literal["recent", "opportunity", "entry", "risk", "confidence"] = "recent",
                            page: int = Query(1, ge=1, le=10_000), page_size: int = Query(50, ge=1, le=200)
                            ) -> dict[str, Any]:
    from app.intel.alpha.models import Av2Evaluation as E

    q = select(E).where(E.as_of >= _now() - timedelta(hours=hours))
    if decision:
        q = q.where(E.decision == decision)
    if chain:
        q = q.where(E.chain == chain)
    col = {"recent": E.as_of, "opportunity": E.opportunity_score, "entry": E.entry_score, "risk": E.risk_score,
           "confidence": E.data_confidence}[sort]
    total = (await session.execute(select(func.count()).select_from(q.subquery()))).scalar() or 0
    rows = (await session.execute(q.order_by(col.desc().nulls_last(), E.id.desc())
                                  .offset((page - 1) * page_size).limit(page_size))).scalars().all()
    return {**LABEL, "total": total, "page": page, "page_size": page_size, "evaluations": [_row(r) for r in rows]}


@router.get("/evaluations/{eval_id}")
async def alpha_evaluation(session: Session, eval_id: int = Path(ge=1)) -> dict[str, Any]:
    from app.intel.alpha.models import Av2Evaluation as E

    e = await session.get(E, eval_id)
    if e is None:
        raise HTTPException(404, "not found")
    own = await _own(session)
    xp = dict(e.explanation or {})
    xp["smart_wallets"] = [w for w in (xp.get("smart_wallets") or []) if w not in own]
    return {**LABEL, **_row(e), "versions": e.versions, "config_id": e.config_id, "inputs_hash": e.inputs_hash,
            "features": e.features, "components": e.components, "gates": e.gates, "ablations": e.ablations,
            "explanation": xp}


@router.get("/evaluations/{eval_id}/reproduce")
async def alpha_reproduce(session: Session, eval_id: int = Path(ge=1)) -> dict[str, Any]:
    """Re-run the evaluation from its stored point-in-time inputs and stored configuration: same decision, scores
    and reason codes, or the difference is reported."""
    from app.intel.alpha import VERSIONS
    from app.intel.alpha import evaluate as EV
    from app.intel.alpha.engine import inputs_hash, restore_ctx
    from app.intel.alpha.models import Av2Config, Av2Evaluation as E

    e = await session.get(E, eval_id)
    if e is None:
        raise HTTPException(404, "not found")
    c = (await session.execute(select(Av2Config).where(Av2Config.config_hash == e.config_hash))).scalar_one_or_none()
    if c is None:
        raise HTTPException(409, "configuration not stored")
    if dict(e.versions or {}) != VERSIONS:
        return {**LABEL, "reproducible_here": False, "reason": "module versions changed since this evaluation",
                "stored_versions": e.versions, "current_versions": VERSIONS}
    ctx, counts = restore_ctx(e.inputs)
    cfg = {"id": c.config_id, "hash": c.config_hash, "body": c.body}
    ev = EV.evaluate(ctx, cfg, own_wallets=await _own(session), ctx_counts=counts)
    same = {"decision": ev["decision"] == e.decision,
            "opportunity_score": ev["opportunity"].get("score") == e.opportunity_score,
            "entry_score": ev["entry"].get("score") == e.entry_score,
            "risk_score": ev["risk"].get("score") == e.risk_score,
            "data_confidence": float(ev["confidence"].get("value") or 0) == e.data_confidence,
            "reason_codes": list(ev["reason_codes"]) == list(e.reason_codes or []),
            "inputs_hash": inputs_hash(e.inputs, c.config_hash) == e.inputs_hash}
    return {**LABEL, "reproducible_here": True, "identical": all(same.values()), "checks": same}


@router.get("/tokens/{chain}/{address}")
async def alpha_token(session: Session, chain: ChainP, address: Address) -> dict[str, Any]:
    from app.intel.alpha.models import Av2Evaluation as E, Av2PhaseTransition as P, Av2Episode as S, Av2Transition as T

    evs = (await session.execute(select(E).where(E.chain == chain, E.token_address == address)
                                 .order_by(E.as_of.desc()).limit(100))).scalars().all()
    if not evs:
        raise HTTPException(404, "not found")
    sigs = (await session.execute(select(S).where(S.chain == chain, S.token_address == address)
                                  .order_by(S.episode))).scalars().all()
    trs = (await session.execute(select(T).where(T.signal_id.in_([s.id for s in sigs]) if sigs else T.id < 0)
                                 .order_by(T.at, T.id))).scalars().all()
    phs = (await session.execute(select(P).where(P.chain == chain, P.token_address == address)
                                 .order_by(P.at).limit(500))).scalars().all()
    return {**LABEL, "history": [_row(e) for e in evs],
            "signals": [{"id": s.id, "episode": s.episode, "status": s.status, "created_at": _iso(s.created_at),
                         "expires_at": _iso(s.expires_at), "terminal_at": _iso(s.terminal_at),
                         "candidate_at": _iso(s.candidate_at), "snapshot": s.snapshot,
                         "transitions": [{"from": t.from_status, "to": t.to_status, "at": _iso(t.at),
                                          "reasons": t.reasons, "eval_id": t.eval_id}
                                         for t in trs if t.signal_id == s.id]} for s in sigs],
            "phase_transitions": [{"from": p.from_phase, "to": p.to_phase, "at": _iso(p.at),
                                   "confidence": p.confidence, "evidence": p.evidence, "missing": p.missing,
                                   "version": p.version} for p in phs]}


@router.get("/signals")
async def alpha_signals(session: Session, status: Literal["DETECTED", "CONFIRMED", "CANDIDATE", "WAITING", "EXPIRED",
                                                          "INVALIDATED"] | None = None,
                        hours: Hours = 72, limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
    from app.intel.alpha.models import Av2Episode as S, Av2Transition as T

    q = select(S).where(S.updated_at >= _now() - timedelta(hours=hours))
    if status:
        q = q.where(S.status == status)
    sigs = (await session.execute(q.order_by(S.updated_at.desc()).limit(limit))).scalars().all()
    last: dict[int, Any] = {}
    if sigs:
        for t in (await session.execute(select(T).where(T.signal_id.in_([s.id for s in sigs]))
                                        .order_by(T.at, T.id))).scalars():
            last[t.signal_id] = t
    now = _now()
    return {**LABEL, "signals": [{
        "id": s.id, "chain": s.chain, "token_address": s.token_address, "episode": s.episode, "status": s.status,
        "created_at": _iso(s.created_at), "updated_at": _iso(s.updated_at), "expires_at": _iso(s.expires_at),
        "terminal_at": _iso(s.terminal_at),
        "age_s": round((now - s.created_at.replace(tzinfo=s.created_at.tzinfo or timezone.utc)).total_seconds()),
        "last_reasons": last[s.id].reasons if s.id in last else None, "snapshot": s.snapshot}
        for s in sigs]}


async def _population(session: AsyncSession, limit: int = 20_000) -> list[dict[str, Any]]:
    from app.intel.alpha.models import Av2Evaluation as E
    from app.intel.features import utc
    from app.intel.models import IntelSignalOutcome as O

    evs = (await session.execute(select(E).where(E.population_event_id.is_not(None))
                                 .order_by(E.as_of, E.id).limit(limit))).scalars().all()
    # one row per population event: the evaluation it was decided on (later passes of a sampled hour carry the
    # same event and outcome; counting them would weight a token by how many passes saw it)
    seen: set[int] = set()
    evs = [e for e in evs if not (e.population_event_id in seen or seen.add(e.population_event_id))]
    ids = [e.population_event_id for e in evs]
    outs: dict[int, dict[str, Any]] = {}
    for i in range(0, len(ids), 500):
        for o in (await session.execute(select(O).where(O.signal_event_id.in_(ids[i:i + 500])))).scalars():
            outs.setdefault(o.signal_event_id, {})[o.horizon] = {
                "status": o.status, "net_return_pct": o.net_return_pct, "first_hit": o.first_hit,
                "mfe_pct": o.mfe_pct, "mae_pct": o.mae_pct,
                "computed_at": utc(o.computed_at) if o.computed_at else None}
    rows = []
    for e in evs:
        comps = e.components or {}
        rows.append({"chain": e.chain, "token": e.token_address, "time": utc(e.as_of),
                     "available_at": utc(e.available_at) if e.available_at else None,
                     "weight": e.sample_weight or 1.0,
                     "decision": e.decision, "ablations": e.ablations, "v1_score": e.v1_score,
                     "v1_hard_fail": (e.features or {}).get("v1_hard_fail"),
                     "security_known": ((comps.get("risk") or {}).get("security_known")),
                     "n_danger_risks": "RISK_AUTHORITIES_AND_FLAGS" in (e.reason_codes or []),
                     "smart_money_score": e.smart_money_score, "early_score": e.early_score,
                     "entry_class": e.entry_class, "entry_score": e.entry_score,
                     "opportunity_score": e.opportunity_score, "round_trip_cost_pct": e.round_trip_cost_pct,
                     "regime": e.regime, "feature_version": (e.versions or {}).get("features"),
                     "outcomes": outs.get(e.population_event_id, {})})
    return rows


@router.get("/compare")
async def alpha_compare(session: Session, horizon: Horizon = "24h", target: Literal[10, 20, 30, 50, 100] = 50,
                        stop: Literal[5, 10, 15, 20] = 20) -> dict[str, Any]:
    from app.intel.alpha.compare import compare

    s = get_settings()
    rows = await _population(session)
    return {**LABEL, **compare(rows, horizon=horizon, target=target, stop=stop,
                               v1_threshold=float(s.live_signal_min_score),
                               early_threshold=float(s.intel_early_signal_min_score))}


@router.get("/calibration")
async def alpha_calibration(session: Session, horizon: Horizon = "24h", target: Literal[10, 20, 30, 50, 100] = 50,
                            stop: Literal[5, 10, 15, 20] = 20,
                            score: Literal["opportunity_score", "entry_score", "v1_score"] = "opportunity_score"
                            ) -> dict[str, Any]:
    from app.intel.alpha.compare import calibration, split_dev

    dev, _ = split_dev(await _population(session))
    return {**LABEL, **calibration(dev, horizon, f"t{target}_s{stop}", score)}


@router.get("/sample-size")
async def alpha_sample_size(session: Session, horizon: Horizon = "24h", target: Literal[10, 20, 30, 50, 100] = 50,
                            stop: Literal[5, 10, 15, 20] = 20) -> dict[str, Any]:
    from app.intel.alpha.compare import split_dev
    from app.intel.alpha.readiness import sample_size_review

    dev, _ = split_dev(await _population(session))
    return {**LABEL, **sample_size_review(dev, horizon=horizon, hit_key=f"t{target}_s{stop}")}


@router.get("/ml-readiness")
async def alpha_ml_readiness(session: Session, horizon: Horizon = "24h", target: Literal[10, 20, 30, 50, 100] = 50,
                             stop: Literal[5, 10, 15, 20] = 20) -> dict[str, Any]:
    from app.intel.alpha.readiness import ml_readiness
    from app.intel.early.models import EdTick

    unknown = (await session.execute(select(func.count()).select_from(EdTick)
                                     .where(EdTick.available_at.is_(None)))).scalar() or 0
    return {**LABEL, **ml_readiness(await _population(session), horizon=horizon, hit_key=f"t{target}_s{stop}",
                                    pit={"ticks_unknown_availability": int(unknown)})}


@router.get("/ml/compare")
async def alpha_ml_compare(session: Session, horizon: Horizon = "24h", target: Literal[10, 20, 30, 50, 100] = 50,
                           stop: Literal[5, 10, 15, 20] = 20) -> dict[str, Any]:
    """V1 vs Alpha V2 vs Alpha ML V3 on the development split, at matched coverage. Read-only.

    V1 and V2 are scored here from their stored scores. V3 is never scored in the API: it is the latest offline
    registry record (INTEL_ML_REGISTRY_DIR), trained by `python -m app.intel.ml train` only once readiness allows."""
    import os
    from pathlib import Path as _P

    from app.intel.early.models import EdTick
    from app.intel.ml.dataset import build
    from app.intel.ml.metrics import auc, precision_at_k
    from app.intel.ml.models import PriorBaseline, V1Baseline
    from app.intel.ml.registry import Registry
    from app.intel.ml.splits import development
    from app.intel.ml.train import readiness

    hit_key = f"t{target}_s{stop}"
    examples, summary = build(await _population(session), horizon=horizon, hit_key=hit_key)
    summary["ticks_unknown_availability"] = int((await session.execute(
        select(func.count()).select_from(EdTick).where(EdTick.available_at.is_(None)))).scalar() or 0)
    dev = development(examples)
    y = [e["y"] for e in dev]
    k = max(5, len(dev) // 10)
    arms: dict[str, Any] = {}
    for name, model in (("v1", V1Baseline()), ("v2", PriorBaseline())):
        sc = model.predict(dev)
        arms[name] = {"score": model.to_dict()["score"], "auc": auc(sc, y) if dev else None,
                      "precision_at_k": precision_at_k(sc, y, k) if dev else None}
    v3: dict[str, Any] = {"status": "none", "note": "No model: training waits for READY_FOR_OFFLINE_EXPERIMENT."}
    root = os.environ.get("INTEL_ML_REGISTRY_DIR")
    if root and _P(root, "index.json").exists():
        recs = [r for r in Registry(_P(root)).list() if r.get("label") == hit_key and r.get("horizon") == horizon]
        if recs:
            v3 = {**recs[-1], "note": "Walk-forward means from the offline run (development folds), not live scores."}
    return {**LABEL, "label": hit_key, "horizon": horizon, "k": k, "development_examples": len(dev),
            "dataset": {key: summary.get(key) for key in ("examples", "tokens", "positive_tokens", "positive_rate",
                                                          "first", "last", "hash")},
            "readiness": readiness(examples, summary, horizon=horizon, hit_key=hit_key),
            "arms": arms, "v3": v3,
            "never": "Research comparison only. No arm here, including V3, is used by any trading or paper path."}
