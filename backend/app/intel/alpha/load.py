"""Point-in-time loading of Alpha V2 contexts. Every query is bounded by `as_of` on the column that says when Sirb
could first have known the row (available_at, ingested_at, detected_at, observed_at). Nothing after as_of is read,
so an evaluation re-run later for the same as_of sees the same inputs (except rows ingested late, which are
excluded by their ingestion time)."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select

from app.intel.alpha.features import Ctx
from app.intel.features import utc

LOOKBACK = timedelta(hours=2)
TERMINAL = ("EXPIRED", "INVALIDATED")


def _f(v: Any) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _coverage(gaps: list[tuple[datetime, datetime | None]], a: datetime, b: datetime) -> float:
    span = (b - a).total_seconds()
    lost = 0.0
    for s, e in gaps:
        lo, hi = max(s, a), min(e or b, b)
        if hi > lo:
            lost += (hi - lo).total_seconds()
    return round(max(0.0, 1 - lost / span), 4) if span > 0 else 1.0


async def sol_usd_at(session: Any, t: datetime) -> tuple[float | None, list[tuple[datetime, float]]]:
    from app.intel.sm.sync import sol_price_series

    series = [(ts, float(p)) for ts, p in await sol_price_series(session, t - timedelta(hours=6), t) if ts <= t]
    recent = [p for ts, p in series if (t - ts).total_seconds() <= 1200]
    return (recent[-1] if recent else None), series


async def load_contexts(session: Any, chain: str, tokens: list[str], as_of: datetime
                        ) -> tuple[dict[str, Ctx], dict[str, dict[str, Any]]]:
    from app.intel.alpha.models import Av2Evaluation, Av2Signal
    from app.intel.early.models import EdEvent, EdLaunch, EdManipulation, EdStreamGap, EdTick, EdTokenScore
    from app.intel.models import CandidateObservation, FeatureSnapshot, PriceObservation
    from app.intel.sm.models import SmTokenScore

    start = as_of - LOOKBACK
    ctx = {t: Ctx(chain=chain, token=t, as_of=as_of) for t in tokens}
    counts: dict[str, dict[str, Any]] = {t: {} for t in tokens}
    sol, _series = await sol_usd_at(session, as_of) if chain == "solana" else (None, [])
    gaps = [(utc(a), utc(b)) for a, b in (await session.execute(
        select(EdStreamGap.started_at, EdStreamGap.ended_at).where(
            EdStreamGap.started_at <= as_of,
            (EdStreamGap.ended_at.is_(None)) | (EdStreamGap.ended_at >= as_of - timedelta(minutes=15))))).all()]
    cov = _coverage(gaps, as_of - timedelta(minutes=15), as_of) if gaps else None
    for i in range(0, len(tokens), 200):
        part = tokens[i:i + 200]
        # V1 feature snapshots: market path, latest features, security
        rows = (await session.execute(select(
            FeatureSnapshot.token_address, FeatureSnapshot.observed_at, FeatureSnapshot.features,
            FeatureSnapshot.provenance, FeatureSnapshot.score_total, FeatureSnapshot.score_hard_fail).where(
            FeatureSnapshot.chain == chain, FeatureSnapshot.token_address.in_(part),
            FeatureSnapshot.available_at <= as_of, FeatureSnapshot.observed_at >= start)
            .order_by(FeatureSnapshot.observed_at))).all()
        for tok, at, feats, prov, total, hard in rows:
            c = ctx[tok]
            at = utc(at)
            feats = feats or {}
            if feats.get("price_usd"):
                c.price_path.append((at, float(feats["price_usd"]), "snapshot"))
            if feats.get("liquidity_usd") is not None:
                c.liq_path.append((at, float(feats["liquidity_usd"])))
            c.snapshot = {"features": feats, "score_total": total, "score_hard_fail": hard}
            c.snapshot_at = at
            sec = ((prov or {}).get("sources") or {}).get("security") or {}
            if sec.get("fetched_at"):
                try:
                    c.security_at = utc(datetime.fromisoformat(sec["fetched_at"]))
                except ValueError:
                    pass
            age = feats.get("token_age_minutes")
            if age is not None and c.pool_created_at is None:
                c.pool_created_at = at - timedelta(minutes=float(age))
        # price observations (outcome tracker / DexScreener): usable once ingested
        for tok, ts, px, liq in (await session.execute(select(
                PriceObservation.token_address, PriceObservation.ts, PriceObservation.price_usd,
                PriceObservation.liquidity_usd).where(
                PriceObservation.chain == chain, PriceObservation.token_address.in_(part),
                PriceObservation.ts <= as_of, PriceObservation.ts >= start, PriceObservation.ingested_at <= as_of,
                PriceObservation.interval_s == 0))).all():
            if px is not None:
                ctx[tok].price_path.append((utc(ts), float(px), "price_obs"))
            if liq is not None:
                ctx[tok].liq_path.append((utc(ts), float(liq)))
        # discovery: first time the scanner saw the token, and the sources then
        for tok, first, srcs in (await session.execute(select(
                CandidateObservation.token_address, func.min(CandidateObservation.observed_at),
                func.max(CandidateObservation.discovery_sources)).where(
                CandidateObservation.chain == chain, CandidateObservation.token_address.in_(part),
                CandidateObservation.observed_at <= as_of).group_by(CandidateObservation.token_address))).all():
            ctx[tok].discovered_at = utc(first)
            ctx[tok].discovery_sources = list(srcs or []) if isinstance(srcs, list) else []
        for ln in (await session.execute(select(EdLaunch).where(
                EdLaunch.chain == chain, EdLaunch.token_address.in_(part), EdLaunch.created_at <= as_of))).scalars():
            ctx[ln.token_address].created_at = utc(ln.created_at)
        for tok, ft in (await session.execute(select(EdEvent.token_address, func.min(EdEvent.detected_at)).where(
                EdEvent.chain == chain, EdEvent.token_address.in_(part), EdEvent.kind == "FIRST_TRADE",
                EdEvent.available_at <= as_of).group_by(EdEvent.token_address))).all():
            ctx[tok].first_trade_at = utc(ft)
        # early discovery: latest token score as of
        for r in (await session.execute(select(EdTokenScore).where(
                EdTokenScore.chain == chain, EdTokenScore.token_address.in_(part),
                EdTokenScore.available_at <= as_of, EdTokenScore.available_at >= start)
                .order_by(EdTokenScore.available_at))).scalars():
            c = ctx[r.token_address]
            c.early = {"early_score": r.early_score, "lifecycle": r.lifecycle, "risk_score": r.risk_score,
                       "risk": r.risk, "deployer": r.deployer, "features": r.features, "first_buyers": r.first_buyers,
                       "early_components": r.early_components, "decision": r.decision}
            c.early_at = utc(r.available_at)
            if r.first_detected_at and (c.discovered_at is None or utc(r.first_detected_at) < c.discovered_at):
                c.discovered_at = utc(r.first_detected_at)
        # Smart Money V2: latest token score as of
        for r in (await session.execute(select(SmTokenScore).where(
                SmTokenScore.chain == chain, SmTokenScore.token_address.in_(part),
                SmTokenScore.available_at <= as_of).order_by(SmTokenScore.available_at))).scalars():
            c = ctx[r.token_address]
            c.sm = {"v2_score": r.v2_score, "components": r.components, "accumulation": r.accumulation,
                    "version": r.version}
            c.sm_at = utc(r.available_at)
            m = (r.accumulation or {}).get("minutes_since_first_qualified_entry")
            c.first_smart_entry_at = utc(r.observed_at) - timedelta(minutes=float(m)) if m is not None else None
            counts[r.token_address]["cluster_confidence"] = 1.0 if (r.evidence or {}).get("clusters_loaded") else None
        # manipulation indicators: latest per kind as of
        latest: dict[tuple[str, str], Any] = {}
        for r in (await session.execute(select(EdManipulation).where(
                EdManipulation.chain == chain, EdManipulation.token_address.in_(part),
                EdManipulation.observed_at <= as_of, EdManipulation.observed_at >= start)
                .order_by(EdManipulation.observed_at))).scalars():
            latest[(r.token_address, r.kind)] = r
        for (tok, _), r in latest.items():
            ctx[tok].indicators.append({"kind": r.kind, "status": r.status, "severity": r.severity,
                                        "confidence": r.confidence, "coverage": r.coverage,
                                        "observed_at": utc(r.observed_at).isoformat()})
        # ticks: USD path from native prices (SOL/USD as of each tick), last curve state
        if chain == "solana":
            for tok, ts, kind, pn, liqraw in (await session.execute(select(
                    EdTick.token_address, EdTick.ts, EdTick.kind, EdTick.price_native, EdTick.liquidity_native_raw)
                    .where(EdTick.chain == chain, EdTick.token_address.in_(part), EdTick.ts <= as_of,
                           EdTick.ts >= as_of - timedelta(minutes=30)).order_by(EdTick.ts))).all():
                c = ctx[tok]
                ts = utc(ts)
                c.last_tick_at = ts
                if pn is not None and sol:
                    c.price_path.append((ts, float(Decimal(pn)) * sol, "tick"))
                if kind == "curve_state" and liqraw is not None:
                    c.curve = {"real_sol_lamports": int(liqraw), "price_native": _f(pn), "ts": ts.isoformat()}
        # the active research signal (for decay and invalidation)
        for s in (await session.execute(select(Av2Signal).where(
                Av2Signal.chain == chain, Av2Signal.token_address.in_(part)).order_by(Av2Signal.episode))).scalars():
            c = ctx[s.token_address]
            c.prior = {"signal_id": s.id, "status": s.status, "episode": s.episode, "created_at": utc(s.created_at),
                       "expires_at": utc(s.expires_at), "terminal_at": utc(s.terminal_at),
                       **(s.snapshot or {})}
        for tok, ph in (await session.execute(select(Av2Evaluation.token_address, Av2Evaluation.phase).where(
                Av2Evaluation.chain == chain, Av2Evaluation.token_address.in_(part), Av2Evaluation.as_of < as_of)
                .order_by(Av2Evaluation.as_of))).all():
            if ctx[tok].prior is None:
                ctx[tok].prior = {"phase_only": True}
            ctx[tok].prior["phase"] = ph
    for t, c in ctx.items():
        c.price_path.sort(key=lambda x: x[0])
        c.liq_path.sort(key=lambda x: x[0])
        c.sol_usd = sol
        c.gaps = gaps
        c.coverage = cov
        snap_px = [p for ts, p, s in c.price_path if s == "snapshot"]
        tick_px = [p for ts, p, s in c.price_path if s == "tick"]
        if snap_px and tick_px:
            a, b = snap_px[-1], tick_px[-1]
            counts[t]["source_agreement"] = round(max(0.0, 1 - abs(a - b) / max(b, 1e-18) / 0.2), 3)
        if c.prior and c.prior.get("phase_only"):
            c.prior = {"phase": c.prior.get("phase")}
    return ctx, counts


async def candidates(session: Any, now: datetime, lookback: timedelta, limit: int) -> dict[str, list[str]]:
    """Tokens the scanner captured or early discovery scored recently, most recent first, per chain."""
    from app.intel.early.models import EdTokenScore
    from app.intel.models import FeatureSnapshot

    seen: dict[tuple[str, str], datetime] = {}
    for ch, tok, at in (await session.execute(select(
            FeatureSnapshot.chain, FeatureSnapshot.token_address, func.max(FeatureSnapshot.available_at)).where(
            FeatureSnapshot.available_at > now - lookback, FeatureSnapshot.available_at <= now)
            .group_by(FeatureSnapshot.chain, FeatureSnapshot.token_address))).all():
        seen[(ch, tok)] = utc(at)
    for ch, tok, at in (await session.execute(select(
            EdTokenScore.chain, EdTokenScore.token_address, func.max(EdTokenScore.available_at)).where(
            EdTokenScore.available_at > now - lookback, EdTokenScore.available_at <= now)
            .group_by(EdTokenScore.chain, EdTokenScore.token_address))).all():
        k = (ch, tok)
        seen[k] = max(seen.get(k, utc(at)), utc(at))
    picked = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    out: dict[str, list[str]] = defaultdict(list)
    for (ch, tok), _ in picked:
        out[ch].append(tok)
    return dict(out)


async def regime_inputs(session: Any, chain: str, as_of: datetime) -> dict[str, Any]:
    from app.intel.early.models import EdLaunch
    from app.intel.models import FeatureSnapshot, MarketRegimeSnapshot

    b = (await session.execute(select(MarketRegimeSnapshot).where(
        MarketRegimeSnapshot.chain == chain, MarketRegimeSnapshot.observed_at <= as_of,
        MarketRegimeSnapshot.observed_at >= as_of - timedelta(hours=1)).order_by(
        MarketRegimeSnapshot.observed_at.desc()).limit(1))).scalar_one_or_none()
    v1 = None if b is None else {"regime": b.regime, "median_change_h1": b.median_change_h1,
                                  "share_up_h1": b.share_up_h1, "n_candidates": b.n_candidates}
    native = None
    if chain == "solana":
        from app.intel.alpha.regime import native_stats

        _, series = await sol_usd_at(session, as_of)
        native = native_stats([(t, p) for t, p in series if t >= as_of - timedelta(hours=6)], as_of)
    last_h = int((await session.execute(select(func.count()).select_from(EdLaunch).where(
        EdLaunch.chain == chain, EdLaunch.created_at > as_of - timedelta(hours=1),
        EdLaunch.created_at <= as_of))).scalar() or 0)
    day = int((await session.execute(select(func.count()).select_from(EdLaunch).where(
        EdLaunch.chain == chain, EdLaunch.created_at > as_of - timedelta(hours=25),
        EdLaunch.created_at <= as_of - timedelta(hours=1)))).scalar() or 0)
    outs = (await session.execute(select(EdLaunch.outcome).where(
        EdLaunch.chain == chain, EdLaunch.outcome_known_at <= as_of,
        EdLaunch.outcome_known_at > as_of - timedelta(hours=24), EdLaunch.outcome != "open"))).scalars().all()
    died = sum(1 for o in outs if o in ("died", "rugged"))
    liqs = [float(x) for x in (await session.execute(select(FeatureSnapshot.features["liquidity_usd"]).where(
        FeatureSnapshot.chain == chain, FeatureSnapshot.available_at <= as_of,
        FeatureSnapshot.available_at > as_of - timedelta(minutes=30)).limit(2000))).scalars().all()
            if _f(x) is not None]
    import statistics

    return {"v1_bucket": v1, "native": native, "launches_last_h": last_h if day else None,
            "launches_avg_h": day / 24 if day else None, "died_share_24h": died / len(outs) if outs else None,
            "n_outcomes_24h": len(outs), "median_liquidity_usd": statistics.median(liqs) if len(liqs) >= 10 else None}
