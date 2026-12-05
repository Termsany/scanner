"""Historical data engine: turn one scanner cycle into point-in-time records (INTEL_CAPTURE_ENABLED).

The scanner hands over what it already holds in memory (no extra provider call) and carries on; the write runs
as a background task with a timeout. If the previous capture is still running, this cycle's capture is dropped
and counted (`capture_dropped`), so a slow database can never slow the scanner down.

Records per cycle
  * one CandidateObservation per candidate: DISCOVERED (no market data), REJECTED (+reason) or EVALUATED;
  * one FeatureSnapshot per candidate with market data (rejected ones included);
  * SignalEvents: V1 signals (production_v1), V1 score >= INTEL_RESEARCH_MIN_SCORE (research), a deterministic
    sample of lower scores (research, weighted 1/rate) and shadow scores (INTEL_SHADOW_ENABLED);
  * one MarketRegimeSnapshot per chain per 15-minute bucket.
"""

from __future__ import annotations

import asyncio
import logging
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.intel import features as F
from app.intel.lifecycle import path
from app.intel.models import (
    CandidateObservation,
    FeatureSnapshot,
    MarketRegimeSnapshot,
    SignalEvent,
    State,
)
from app.intel.shadow import SHADOW_SCORERS
from app.intel.store import dq, heartbeat, ids_by_key, insert_ignore

log = logging.getLogger("intel.capture")

V1_STRATEGY = ("v1_baseline", "1.0.0")
V1_RESEARCH = ("v1_research", "1.0.0")
REGIME_VERSION = "rg-1.0.0"
REGIME_BUCKET_MIN = 15
TRACK_DAYS = 7
TRACK_GRACE = timedelta(hours=1)


@dataclass
class Scored:
    m: Any
    sec: Any
    sm: Any
    score: Any
    signal_id: int | None = None      # signals.id when V1 signalled
    reason: str | None = None         # why V1 did not signal: below_threshold | hard_fail | cooldown


@dataclass
class CycleCapture:
    cycle_id: str
    observed_at: datetime
    candidates: dict[tuple[Any, str], set[str]]
    with_market: dict[tuple[Any, str], Any]                       # key -> MarketMetrics
    rejected: dict[tuple[Any, str], str] = field(default_factory=dict)   # key -> reason (filters / cycle cap)
    scored: list[Scored] = field(default_factory=list)


def sampled(k: str, rate: float) -> bool:
    """Deterministic: the same candidate key is always in or out of the sample."""
    if rate <= 0:
        return False
    if rate >= 1:
        return True
    return int(k[:8], 16) / 0xFFFFFFFF < rate


def _cv(chain: Any) -> str:
    return str(getattr(chain, "value", chain))


def _dec(v: Any) -> Decimal | None:
    if v is None:
        return None
    try:
        d = Decimal(str(v))
    except Exception:
        return None
    return d if d.is_finite() else None


def regime(changes: list[float]) -> tuple[str, float | None, float | None]:
    """risk_on / neutral / risk_off from the 1h price changes of the cycle's candidates; unknown under 10."""
    vals = [c for c in changes if c is not None]
    if len(vals) < 10:
        return "unknown", None, None
    med = statistics.median(vals)
    up = sum(1 for c in vals if c > 0) / len(vals)
    if up >= 0.6 and med > 0:
        return "risk_on", med, up
    if up <= 0.4 and med < 0:
        return "risk_off", med, up
    return "neutral", med, up


def build_records(cap: CycleCapture, *, research_min_score: int, negative_rate: float,
                  shadow: bool, max_rows: int, full: bool = True,
                  recent: set[tuple[str, str, str]] | None = None) -> dict[str, Any]:
    """Pure: the rows one cycle produces. Events reference snapshots by snapshot_key (ids come later).

    full=False (cycles between INTEL_CAPTURE_EVERY_N_CYCLES): only candidates that produce an event are written.
    recent: (strategy, chain, token) that already had an event inside the cooldown -> no new event (V1 signals,
    which mirror the real signals table, are never suppressed)."""
    recent = recent or set()
    suppressed = 0
    t = F.utc(cap.observed_at)
    obs: list[dict[str, Any]] = []
    snaps: dict[str, dict[str, Any]] = {}
    events: list[dict[str, Any]] = []
    scored_by_key = {(s.m.chain, s.m.address): s for s in cap.scored}
    track_until = t + timedelta(days=TRACK_DAYS) + TRACK_GRACE

    for k in list(cap.candidates)[:max_rows]:
        chain, addr = k
        sources = sorted(cap.candidates[k])
        m = cap.with_market.get(k)
        s = scored_by_key.get(k)
        base = {"observation_key": F.key(_cv(chain), addr, cap.cycle_id), "cycle_id": cap.cycle_id,
                "chain": _cv(chain), "token_address": addr, "discovery_sources": sources, "observed_at": t,
                "provider": "dexscreener", "symbol": (getattr(m, "symbol", "") or "")[:64] if m else ""}
        if m is None:
            if full:
                obs.append({**base, "stage": "DISCOVERED", "reject_reason": "no_market_data"})
            continue
        snap = F.build_features(m, s.sec if s else None, s.sm if s else None, s.score if s else None, t)
        if s is None:
            if full:
                snaps[snap["snapshot_key"]] = snap
                obs.append({**base, "stage": "REJECTED", "reject_reason": cap.rejected.get(k, "filtered"),
                            "_snap": snap["snapshot_key"]})
            continue
        n_before = len(events)
        total = int(s.score.total)
        this_obs = ({**base, "stage": "EVALUATED", "reject_reason": None if s.signal_id else s.reason,
                    "score_total": total, "score_version": s.score.version, "signalled": s.signal_id is not None,
                    "legacy_signal_id": s.signal_id, "_snap": snap["snapshot_key"]})
        common = {"chain": _cv(chain), "token_address": addr, "symbol": base["symbol"], "signal_time": t,
                  "entry_price_usd": _dec(m.price_usd), "entry_liquidity_usd": _dec(m.liquidity_usd),
                  "track_until": track_until, "_snap": snap["snapshot_key"]}
        if s.signal_id is not None:
            sid, ver = V1_STRATEGY
            events.append({**common, "event_key": F.key(sid, ver, "legacy", s.signal_id), "strategy_id": sid,
                           "strategy_version": ver, "mode": "production_v1", "decision": "signalled",
                           "score": float(total), "sample_weight": 1.0, "legacy_signal_id": s.signal_id,
                           "state": State.TRACKING,
                           "state_history": path([State.DISCOVERED, State.EVALUATED, State.SIGNALLED,
                                                  State.TRACKING], t)})
        else:
            sid, ver = V1_RESEARCH
            ek = F.key(sid, ver, _cv(chain), addr, cap.cycle_id)
            weight = None
            if total >= research_min_score:
                weight = 1.0
            elif sampled(ek, negative_rate):
                weight = 1.0 / negative_rate
            if weight is not None and (sid, _cv(chain), addr) in recent:
                suppressed += 1
            elif weight is not None:
                events.append({**common, "event_key": ek, "strategy_id": sid, "strategy_version": ver,
                               "mode": "research", "decision": "rejected", "score": float(total),
                               "sample_weight": weight, "state": State.TRACKING,
                               "state_history": path([State.DISCOVERED, State.EVALUATED, State.REJECTED,
                                                      State.TRACKING], t, {State.REJECTED: s.reason or ""})})
        if shadow:
            for sc in SHADOW_SCORERS:
                try:
                    val = sc.fn(snap["features"], snap)
                except Exception:      # an experimental scorer must never break capture
                    val = None
                if val is None or val < sc.threshold:
                    continue
                if (sc.strategy_id, _cv(chain), addr) in recent:
                    suppressed += 1
                    continue
                events.append({**common, "event_key": F.key(sc.strategy_id, sc.version, _cv(chain), addr,
                                                            cap.cycle_id),
                               "strategy_id": sc.strategy_id, "strategy_version": sc.version, "mode": "shadow",
                               "decision": "signalled", "score": float(val), "sample_weight": 1.0,
                               "state": State.TRACKING,
                               "state_history": path([State.DISCOVERED, State.EVALUATED, State.SIGNALLED,
                                                      State.TRACKING], t)})
        if full or len(events) > n_before:
            snaps[snap["snapshot_key"]] = snap
            obs.append(this_obs)

    regimes = []
    by_chain: dict[str, list[float]] = {}
    for m in cap.with_market.values():
        by_chain.setdefault(_cv(m.chain), []).append(m.price_change_h1)
    bucket = t.replace(minute=t.minute - t.minute % REGIME_BUCKET_MIN, second=0, microsecond=0)
    for chain, changes in (by_chain.items() if full else ()):
        label, med, up = regime(changes)
        vol = sum((m.volume_h1 or 0.0) for m in cap.with_market.values() if _cv(m.chain) == chain)
        regimes.append({"chain": chain, "bucket_start": bucket, "method_version": REGIME_VERSION, "regime": label,
                        "n_candidates": len(changes), "median_change_h1": med, "share_up_h1": up,
                        "total_volume_h1": _dec(round(vol, 2)), "observed_at": t})
    return {"observations": obs, "snapshots": list(snaps.values()), "events": events, "regimes": regimes,
            "suppressed": suppressed}


async def write_capture(session: AsyncSession, cap: CycleCapture, *, research_min_score: int = 50,
                        negative_rate: float = 0.05, shadow: bool = False, cooldown_s: int = 3600,
                        max_rows: int = 2000, full: bool = True) -> dict[str, int]:
    """Write one cycle idempotently. Re-running the same cycle inserts nothing new."""
    t = F.utc(cap.observed_at)
    # duplicate suppression: one event per (strategy, token) per cooldown, across cycles and restarts
    since = t - timedelta(seconds=cooldown_s)
    tokens = {a for _, a in cap.candidates}
    recent: set[tuple[str, str, str]] = set()
    tl = list(tokens)
    for i in range(0, len(tl), 500):
        recent |= set((await session.execute(
            select(SignalEvent.strategy_id, SignalEvent.chain, SignalEvent.token_address)
            .where(SignalEvent.signal_time > since, SignalEvent.signal_time <= t,
                   SignalEvent.token_address.in_(tl[i:i + 500])))).all())
    from app.intel.pace import offload

    # building ~1,000 rows is pure CPU: a worker thread keeps the scanner's event loop free meanwhile
    rec = await offload(build_records, cap, research_min_score=research_min_score, negative_rate=negative_rate,
                        shadow=shadow, max_rows=max_rows, full=full, recent=recent)
    stats = {"observations": 0, "snapshots": 0, "events": 0, "duplicates": 0, "suppressed": rec["suppressed"]}

    snaps = rec["snapshots"]
    stats["snapshots"] = await insert_ignore(session, FeatureSnapshot, snaps, ["snapshot_key"])
    sid = await ids_by_key(session, FeatureSnapshot, "snapshot_key", [s["snapshot_key"] for s in snaps])

    obs = []
    for o in rec["observations"]:
        o = dict(o)
        o["feature_snapshot_id"] = sid.get(o.pop("_snap", None) or "")
        obs.append(o)
    stats["observations"] = await insert_ignore(session, CandidateObservation, obs, ["observation_key"])
    stats["duplicates"] += len(obs) - stats["observations"]

    events = rec["events"]
    if events:
        keep = []
        for e in events:
            e = dict(e)
            e["feature_snapshot_id"] = sid.get(e.pop("_snap", None) or "")
            keep.append(e)
        stats["events"] = await insert_ignore(session, SignalEvent, keep, ["event_key"])
        stats["duplicates"] += len(keep) - stats["events"]

    await insert_ignore(session, MarketRegimeSnapshot, rec["regimes"], ["chain", "bucket_start", "method_version"])

    missing: dict[str, int] = {}
    stale: dict[str, int] = {}
    for s in snaps:
        for f in s["missing_fields"]:
            missing[f] = missing.get(f, 0) + 1
        for f in s["stale_fields"]:
            stale[f] = stale.get(f, 0) + 1
    if missing:
        dq(session, "missing_field", count=sum(missing.values()), detail={"cycle": cap.cycle_id, "fields": missing,
                                                                          "snapshots": len(snaps)}, at=t)
    if stale:
        dq(session, "stale_field", count=sum(stale.values()), detail={"cycle": cap.cycle_id, "fields": stale}, at=t)
    if stats["duplicates"]:
        dq(session, "duplicate", count=stats["duplicates"], detail={"cycle": cap.cycle_id}, at=t)
    await heartbeat(session, "worker:capture", last_cycle=cap.cycle_id, **stats)
    return stats


class CaptureDispatcher:
    """Owned by the scanner. Fire-and-forget with a timeout; at most one capture in flight."""

    def __init__(self, settings: Any, session_factory: Any) -> None:
        self.settings = settings
        self.session_factory = session_factory
        self._task: asyncio.Task | None = None
        self.dropped = 0
        self._n = 0

    @property
    def enabled(self) -> bool:
        return bool(self.settings.intel_capture_enabled)

    def submit(self, cap: CycleCapture) -> bool:
        if not self.enabled:
            return False
        if self._task is not None and not self._task.done():
            self.dropped += 1
            log.warning("intel capture still running; cycle %s dropped (%d so far)", cap.cycle_id, self.dropped)
            return False
        every = max(1, int(getattr(self.settings, "intel_capture_every_n_cycles", 1)))
        full = self._n % every == 0
        self._n += 1
        self._task = asyncio.create_task(self._run(cap, full), name="intel-capture")
        return True

    async def _note_drop(self, cycle_id: str) -> None:
        try:
            async with self.session_factory() as session:
                dq(session, "capture_dropped", detail={"cycle": cycle_id})
                await session.commit()
        except Exception:
            log.debug("could not record dropped capture", exc_info=True)

    async def _run(self, cap: CycleCapture, full: bool = True) -> None:
        s = self.settings
        from app.intel.pace import configure

        configure(s)
        try:
            async with asyncio.timeout(s.intel_capture_timeout_seconds):
                async with self.session_factory() as session:
                    stats = await write_capture(
                        session, cap, research_min_score=s.intel_research_min_score,
                        negative_rate=s.intel_negative_sample_rate, shadow=s.intel_shadow_enabled,
                        cooldown_s=s.intel_research_cooldown_seconds, max_rows=s.intel_capture_max_per_cycle,
                        full=full)
                    if self.dropped:
                        dq(session, "capture_dropped", count=self.dropped, detail={"before": cap.cycle_id})
                        self.dropped = 0
                    await session.commit()
            log.debug("intel capture %s: %s", cap.cycle_id, stats)
        except TimeoutError:
            log.warning("intel capture %s timed out", cap.cycle_id)
            await self._note_drop(cap.cycle_id)
        except Exception:
            log.exception("intel capture %s failed", cap.cycle_id)

    async def wait(self) -> None:
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)


async def table_counts(session: AsyncSession) -> dict[str, int]:
    from app.intel import models as M
    from app.intel.sm import models as SM

    out = {}
    for model in (M.CandidateObservation, M.FeatureSnapshot, M.SignalEvent, M.IntelSignalOutcome,
                  M.PriceObservation, M.WalletPerformanceSnapshot, M.MarketRegimeSnapshot, M.StrategyVersion,
                  M.BacktestRun, M.BacktestTrade, M.DataQualityEvent, SM.SmWallet, SM.SmRegistryEvent,
                  SM.SmDiscovery, SM.SmWalletTx, SM.SmWalletMetrics, SM.SmEdge, SM.SmCluster, SM.SmWalletEntry,
                  SM.SmTokenScore, SM.SmInsiderSignal):
        out[model.__tablename__] = int((await session.execute(select(func.count()).select_from(model))).scalar() or 0)
    return out


# ---- transport codec (Phase 7: the capture crosses a process boundary as JSON) ----------------------------------
def _dump(obj: Any) -> Any:
    if obj is None:
        return None
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    return obj


def capture_to_body(cap: CycleCapture) -> dict[str, Any]:
    """Plain JSON. Runs on the scanner's publisher task (not on the hand-over path)."""
    return {
        "cycle_id": cap.cycle_id, "observed_at": F.utc(cap.observed_at).isoformat(),
        "candidates": [[_cv(c), a, sorted(v)] for (c, a), v in cap.candidates.items()],
        "with_market": [_dump(m) for m in cap.with_market.values()],
        "rejected": [[_cv(c), a, r] for (c, a), r in cap.rejected.items()],
        "scored": [{"m": _dump(s.m), "sec": _dump(s.sec), "sm": _dump(s.sm), "score": _dump(s.score),
                    "signal_id": s.signal_id, "reason": s.reason} for s in cap.scored],
    }


async def capture_to_body_async(cap: CycleCapture, chunk: int = 50) -> dict[str, Any]:
    """Same as capture_to_body, yielding the scanner's event loop every `chunk` objects."""
    wm, sc = [], []
    for i, m in enumerate(cap.with_market.values()):
        wm.append(_dump(m))
        if i % chunk == chunk - 1:
            await asyncio.sleep(0)
    for i, s in enumerate(cap.scored):
        sc.append({"m": _dump(s.m), "sec": _dump(s.sec), "sm": _dump(s.sm), "score": _dump(s.score),
                   "signal_id": s.signal_id, "reason": s.reason})
        if i % chunk == chunk - 1:
            await asyncio.sleep(0)
    return {"cycle_id": cap.cycle_id, "observed_at": F.utc(cap.observed_at).isoformat(),
            "candidates": [[_cv(c), a, sorted(v)] for (c, a), v in cap.candidates.items()],
            "with_market": wm, "rejected": [[_cv(c), a, r] for (c, a), r in cap.rejected.items()], "scored": sc}


def capture_from_body(body: dict[str, Any]) -> CycleCapture:
    """Rebuild the scanner's objects with the same pydantic models, so build_records sees what it always saw."""
    from app.models import Chain
    from app.schemas import MarketMetrics, ScoreBreakdown, SecurityReport, SmartMoneyInfo

    def mk(model: Any, d: Any) -> Any:
        return None if d is None else model.model_validate(d)

    with_market = {}
    for d in body.get("with_market") or []:
        m = MarketMetrics.model_validate(d)
        with_market[(m.chain, m.address)] = m
    scored = []
    for s in body.get("scored") or []:
        m = MarketMetrics.model_validate(s["m"])
        scored.append(Scored(m=m, sec=mk(SecurityReport, s.get("sec")), sm=mk(SmartMoneyInfo, s.get("sm")),
                             score=mk(ScoreBreakdown, s.get("score")), signal_id=s.get("signal_id"),
                             reason=s.get("reason")))
    return CycleCapture(
        cycle_id=body["cycle_id"], observed_at=datetime.fromisoformat(body["observed_at"]),
        candidates={(Chain(c), a): set(v) for c, a, v in body.get("candidates") or []},
        with_market=with_market, rejected={(Chain(c), a): r for c, a, r in body.get("rejected") or []},
        scored=scored)


class RemoteCapture:
    """Scanner side in INTEL_WORKER_MODE=remote: same interface as CaptureDispatcher, but the hand-over is a
    bounded queue append; building, writing and every research query happen in the research worker process."""

    def __init__(self, settings: Any, publisher: Any) -> None:
        self.settings = settings
        self.publisher = publisher
        self._n = 0
        self.dropped = 0

    @property
    def enabled(self) -> bool:
        return bool(self.settings.intel_capture_enabled)

    def submit(self, cap: CycleCapture) -> bool:
        if not self.enabled:
            return False
        every = max(1, int(getattr(self.settings, "intel_capture_every_n_cycles", 1)))
        full = self._n % every == 0
        self._n += 1
        async def build() -> dict[str, Any]:
            return {**await capture_to_body_async(cap), "full": full}

        ok = self.publisher.submit("capture", f"capture:{cap.cycle_id}", build)
        if not ok:
            self.dropped += 1
        return ok

    async def wait(self) -> None:
        await self.publisher.flush()
