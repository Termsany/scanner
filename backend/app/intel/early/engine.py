"""Early Discovery shadow engine (INTEL_EARLY_ENABLED, off by default). One bounded pass per interval, on the research
pool, one short transaction per step:

  1 ingest      drain the discovery tap (bounded) and derive events from stored research rows (cursors)
  2 launches    developer sells / liquidity removals onto launches; outcomes labelled when Sirb learns them
  3 evaluate    for up to INTEL_EARLY_TOKENS_PER_PASS recently active tokens, as of now: momentum, lifecycle,
                first buyers, manipulation indicators, deployer reputation, early score, risk, shadow decision
  4 ticks       downsample old ticks to one-minute bars, expire raw ticks and old bars
  5 heartbeat
Nothing here is read by V1 scoring, the paper engine, the live trader or copy trading (tests/test_intel_isolation.py).
Shadow signals are intel_signal_events rows (mode "shadow", strategy "shadow:early_discovery") measured by the
existing outcome tracker; rejected candidates near the threshold are recorded too, with their reasons.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable

from sqlalchemy import func, select, update

from app.intel.features import key, utc

log = logging.getLogger("intel.early")

NEAR_MISS = 15.0          # rejected candidates within this many points of the threshold are tracked for outcomes


class EarlyEngine:
    def __init__(self, settings: Any, session_factory: Any, tap: Any = None, *,
                 rpc: Callable[..., Awaitable[Any]] | None = None, cache: Any = None,
                 clock: Callable[[], datetime] | None = None) -> None:
        from app.intel.early.ingest import Ingestor
        from app.intel.sm.providers import CircuitBreaker

        self.s = settings
        self.sf = session_factory
        self.ingestor = Ingestor(settings, tap, clock)
        self.rpc = rpc
        self.cache = cache
        self.breaker = CircuitBreaker()
        self._local_budget: tuple[int, int] = (0, 0)
        self.budget_clock: Callable[[], float] = time.time
        self.owner = f"{os.getpid()}-{uuid.uuid4().hex[:12]}"
        self.last: dict[str, Any] = {}

    # ---- steps -------------------------------------------------------------------------------------------------
    async def ingest(self, session: Any) -> dict[str, Any]:
        from app.intel.pace import Pacer

        pacer = Pacer.from_settings(self.s)
        tot: dict[str, int] = defaultdict(int)
        deadline = time.monotonic() + float(self.s.intel_discovery_drain_seconds) * 5
        while True:
            r = await self.ingestor.drain(session)
            await session.commit()
            for k, v in r.items():
                tot[k] += v
            if r["items"] < int(self.s.intel_discovery_drain_max) or time.monotonic() > deadline:
                break
            await pacer.pause()
        d = await self.ingestor.derive(session, limit=int(self.s.intel_batch_rows) * 4)
        tot.update({f"derived_{k}": v for k, v in d.items()})
        return dict(tot)

    async def _take(self) -> bool:
        """One slot of the shared research RPC budget (Redis, with the scanner reserve), or a local per-minute
        budget when no cache is configured. Never waits."""
        if self.cache is not None:
            from app.intel.sm.providers import SharedBudget

            return await SharedBudget(self.cache, "solana_rpc", int(self.s.intel_sm_rpc_per_minute),
                                      int(self.s.intel_sm_rpc_scanner_reserve), clock=self.budget_clock
                                      ).try_take("research")
        m = int(self.budget_clock() // 60)
        mm, n = self._local_budget
        if mm != m:
            mm, n = m, 0
        if n >= int(self.s.intel_discovery_rpc_per_minute):
            return False
        self._local_budget = (mm, n + 1)
        return True

    async def enrich(self, session: Any, now: datetime) -> dict[str, int]:
        """Block time for a deterministic sample of new tokens (PumpPortal gives none): getTransaction on the
        creation signature through the shared budget and a circuit breaker. Makes PumpPortal's source delay
        measurable on the sample; never on the trading RPC."""
        import hashlib

        from app.intel.early.models import EdEvent, EdLaunch

        out = {"candidates": 0, "looked_up": 0, "refused_by_budget": 0, "errors": 0, "breaker": 0}
        if self.rpc is None or float(self.s.intel_discovery_rpc_sample_rate) <= 0:
            return out
        rows = (await session.execute(select(EdEvent).where(
            EdEvent.kind == "TOKEN_CREATED", EdEvent.event_time.is_(None), EdEvent.tx.is_not(None),
            EdEvent.detected_at >= now - timedelta(minutes=10)).order_by(EdEvent.detected_at.desc()).limit(200))
                ).scalars().all()
        rate = float(self.s.intel_discovery_rpc_sample_rate)
        pick = [e for e in rows if int(hashlib.sha256(e.tx.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF < rate]
        out["candidates"] = len(pick)
        for e in pick:
            if not self.breaker.allow():
                out["breaker"] += 1
                break
            if not await self._take():
                out["refused_by_budget"] += 1
                break
            try:
                tx = await self.rpc("getTransaction", [e.tx, {"encoding": "json", "commitment": "confirmed",
                                                              "maxSupportedTransactionVersion": 0}])
                self.breaker.success()
            except Exception:
                self.breaker.failure()
                out["errors"] += 1
                continue
            if not tx or not tx.get("blockTime"):
                continue
            bt = datetime.fromtimestamp(int(tx["blockTime"]), tz=timezone.utc)
            e.event_time, e.time_source, e.slot = bt, "chain", tx.get("slot")
            e.commitment = "confirmed"
            e.data = {**(e.data or {}), "enriched": "getTransaction"}
            await session.execute(update(EdLaunch).where(EdLaunch.chain == e.chain,
                                                         EdLaunch.token_address == e.token_address)
                                  .values(created_at=bt, created_time_source="chain"))
            out["looked_up"] += 1
        return out

    async def launches(self, session: Any, now: datetime) -> dict[str, int]:
        from app.intel.early.deployer import Launch, label_outcome
        from app.intel.early.models import EdEvent, EdLaunch, EdTick

        open_ = (await session.execute(select(EdLaunch).where(EdLaunch.outcome.in_(("open",)) | EdLaunch.outcome.is_(None))
                                       .order_by(EdLaunch.created_at).limit(int(self.s.intel_sm_rows_per_step)))
                 ).scalars().all()
        n_dev = n_liq = n_out = 0
        for ln in open_:
            if ln.deployer and ln.dev_sold_at is None:
                t = (await session.execute(select(func.min(EdTick.ts)).where(
                    EdTick.chain == ln.chain, EdTick.token_address == ln.token_address, EdTick.wallet == ln.deployer,
                    EdTick.side < 0))).scalar()
                if t is not None:
                    ln.dev_sold_at = utc(t)
                    n_dev += 1
            if ln.liquidity_removed_at is None:
                t = (await session.execute(select(func.min(EdEvent.detected_at)).where(
                    EdEvent.chain == ln.chain, EdEvent.token_address == ln.token_address,
                    EdEvent.kind == "LIQUIDITY_REMOVED"))).scalar()
                if t is not None and (ln.graduated_at is None or abs(utc(t) - utc(ln.graduated_at)) > timedelta(minutes=10)):
                    ln.liquidity_removed_at = utc(t)
                    n_liq += 1
            if ln.graduated_at is None:
                ds = (await session.execute(select(EdEvent.data).where(
                    EdEvent.chain == ln.chain, EdEvent.token_address == ln.token_address,
                    EdEvent.kind == "BONDING_CURVE_PROGRESS"))).scalars().all()
                mp = max((float((d or {}).get("progress") or 0) for d in ds), default=None)
                if mp is not None:
                    ln.max_progress = mp
            lab = label_outcome(Launch(ln.token_address, utc(ln.created_at), ln.outcome, utc(ln.outcome_known_at),
                                       utc(ln.dev_sold_at), utc(ln.liquidity_removed_at)), now)
            if lab and ln.graduated_at is None:
                ln.outcome, ln.outcome_known_at = lab
                n_out += 1
        return {"checked": len(open_), "dev_sold": n_dev, "liquidity_removed": n_liq, "outcomes": n_out}

    async def _active_tokens(self, session: Any, now: datetime) -> list[tuple[str, str]]:
        from app.intel.early.models import EdEvent, EdTick

        since = now - timedelta(minutes=15)
        a = (await session.execute(select(EdTick.chain, EdTick.token_address, func.max(EdTick.ts)).where(
            EdTick.ts >= since).group_by(EdTick.chain, EdTick.token_address))).all()
        b = (await session.execute(select(EdEvent.chain, EdEvent.token_address, func.max(EdEvent.detected_at)).where(
            EdEvent.detected_at >= since, EdEvent.kind.in_(("TOKEN_CREATED", "POOL_CREATED", "TOKEN_GRADUATED")))
            .group_by(EdEvent.chain, EdEvent.token_address))).all()
        last: dict[tuple[str, str], datetime] = {}
        for c, t, ts in list(a) + list(b):
            k = (c, t)
            last[k] = max(last.get(k, utc(ts)), utc(ts))
        return [k for k, _ in sorted(last.items(), key=lambda kv: kv[1], reverse=True)][
            :int(self.s.intel_early_tokens_per_pass)]

    async def evaluate(self, session: Any, now: datetime) -> dict[str, int]:
        from app.intel.pace import Pacer

        pacer = Pacer.from_settings(self.s)
        toks = await self._active_tokens(session, now)
        stats = {"tokens": len(toks), "scores": 0, "signals": 0, "rejected": 0, "indicators": 0, "transitions": 0}
        per = max(10, int(self.s.intel_batch_rows) // 5)
        for i in range(0, len(toks), per):
            part = toks[i:i + per]
            for chain in sorted({c for c, _ in part}):
                r = await self.evaluate_tokens(session, chain, [t for c, t in part if c == chain], now, pacer)
                for k, v in r.items():
                    stats[k] = stats.get(k, 0) + v
            await session.commit()
            await pacer.pause()
        return stats

    async def evaluate_tokens(self, session: Any, chain: str, tokens: list[str], as_of: datetime, pacer: Any = None
                              ) -> dict[str, int]:
        """Everything as of `as_of`: only rows detected / available by then are read."""
        from app.intel.early import SIGNAL_STRATEGY
        from app.intel.early import deployer as D
        from app.intel.early import first_buyers as FB
        from app.intel.early import lifecycle as LC
        from app.intel.early import manipulation as MI
        from app.intel.early import momentum as MO
        from app.intel.early import score as SC
        from app.intel.early import ticks as TK
        from app.intel.early.models import (EdDeployerSnapshot, EdEvent, EdLaunch, EdLifecycleEvent, EdManipulation,
                                            EdStreamGap, EdTokenScore)
        from app.intel.lifecycle import path
        from app.intel.models import SignalEvent, State
        from app.intel.sm.models import SmTokenScore
        from app.intel.sm.pit import ClusterIndex
        from app.intel.store import insert_ignore

        out = {"scores": 0, "signals": 0, "rejected": 0, "indicators": 0, "transitions": 0}
        if not tokens:
            return out
        lookback = timedelta(seconds=max(900 * 2, int(self.s.intel_early_first_window_s)))
        launches = {ln.token_address: ln for ln in (await session.execute(select(EdLaunch).where(
            EdLaunch.chain == chain, EdLaunch.token_address.in_(tokens)))).scalars().all()}
        starts = {t: min(as_of - lookback, utc(launches[t].created_at)) if t in launches else as_of - lookback
                  for t in tokens}
        ticks: dict[str, list[MO.T]] = {}
        for t in tokens:
            ticks[t] = (await TK.load(session, chain, [t], starts[t], as_of, until_available=as_of)).get(t, [])
        evs = (await session.execute(select(EdEvent.token_address, EdEvent.kind, EdEvent.detected_at,
                                            EdEvent.event_time, EdEvent.data, EdEvent.wallet).where(
            EdEvent.chain == chain, EdEvent.token_address.in_(tokens), EdEvent.available_at <= as_of))).all()
        ev_by: dict[str, list[tuple]] = defaultdict(list)
        for row in evs:
            ev_by[row[0]].append(row)
        gaps = [(utc(a), utc(b)) for a, b in (await session.execute(select(EdStreamGap.started_at, EdStreamGap.ended_at)
                                                                    .where(EdStreamGap.started_at <= as_of,
                                                                           (EdStreamGap.ended_at.is_(None)) |
                                                                           (EdStreamGap.ended_at >= as_of - timedelta(minutes=30))))).all()]
        prev_state = dict((await session.execute(
            select(EdLifecycleEvent.token_address, EdLifecycleEvent.to_state).where(
                EdLifecycleEvent.chain == chain, EdLifecycleEvent.token_address.in_(tokens),
                EdLifecycleEvent.effective_at <= as_of).order_by(EdLifecycleEvent.effective_at))).all())
        sm_v2 = dict((await session.execute(select(SmTokenScore.token_address, SmTokenScore.v2_score).where(
            SmTokenScore.chain == chain, SmTokenScore.token_address.in_(tokens), SmTokenScore.available_at <= as_of)
            .order_by(SmTokenScore.available_at))).all())
        clusters = await ClusterIndex.load(session, chain, as_of)
        deps = sorted({ln.deployer for ln in launches.values() if ln.deployer})
        dep_hist: dict[str, list[D.Launch]] = defaultdict(list)
        for i in range(0, len(deps), 200):
            for ln in (await session.execute(select(EdLaunch).where(EdLaunch.chain == chain,
                                                                    EdLaunch.deployer.in_(deps[i:i + 200]),
                                                                    EdLaunch.created_at < as_of))).scalars().all():
                dep_hist[ln.deployer].append(D.Launch(ln.token_address, utc(ln.created_at), ln.outcome,
                                                      utc(ln.outcome_known_at), utc(ln.dev_sold_at),
                                                      utc(ln.liquidity_removed_at), ln.funder))
        score_rows, ind_rows, lc_rows, dep_rows, sig_rows = [], [], [], [], []
        for tok in tokens:
            if pacer is not None:
                await pacer.tick()
            tk = ticks.get(tok, [])
            ln = launches.get(tok)
            tev = ev_by.get(tok, [])
            launch_at = utc(ln.created_at) if ln else None
            first_seen = min((utc(r[2]) for r in tev), default=None)
            if launch_at is None:
                ft = [utc(r[2]) for r in tev if r[1] in ("FIRST_TRADE", "POOL_CREATED")]
                launch_at = min(ft) if ft else None
            known_at = launch_at or first_seen or as_of
            # point-in-time wallet knowledge: as of launch
            cl = await clusters.at(known_at)
            member_of = cl.member_of if cl else None
            buyers = sorted({t.wallet for t in tk if t.wallet})
            views, classes = await _wallet_views(session, chain, buyers, known_at)
            funded_by = await _funding(session, chain, buyers + ([ln.deployer] if ln and ln.deployer else []), known_at)
            mom = MO.momentum(tk, as_of, gaps=gaps, member_of=member_of)
            states = [t for t in tk if t.kind == "curve_state"]
            swaps = [t for t in tk if t.kind == "swap"]
            covered = _coverage(gaps, as_of - timedelta(minutes=15), as_of)
            grad = next((utc(r[2]) for r in tev if r[1] == "TOKEN_GRADUATED"), None)
            liq_ev = [{"kind": r[1], "at": utc(r[2]), "data": r[4]} for r in tev
                      if r[1] in ("LIQUIDITY_ADDED", "LIQUIDITY_REMOVED")]
            removal = next((e for e in liq_ev if e["kind"] == "LIQUIDITY_REMOVED"
                            and (grad is None or abs(e["at"] - grad) > MI.MIGRATION_WINDOW)), None)
            progress = max((float((r[4] or {}).get("progress") or 0) for r in tev if r[1] == "BONDING_CURVE_PROGRESS"),
                           default=None)
            lc_in = LC.LcInput(as_of=as_of, created_at=utc(ln.created_at) if ln else None,
                               liquidity_at=min((e["at"] for e in liq_ev if e["kind"] == "LIQUIDITY_ADDED"), default=None)
                               or (states[0].ts if states else None),
                               first_trade_at=swaps[0].ts if swaps else
                               min((utc(r[2]) for r in tev if r[1] == "FIRST_TRADE"), default=None),
                               last_activity_at=max((t.ts for t in tk), default=None) or first_seen,
                               graduated_at=grad, progress=progress, n_trades=len(swaps),
                               liquidity_removed={"at": removal["at"].isoformat(), **(removal["data"] or {})}
                               if removal else None, momentum=mom["windows"], has_trades_stream=bool(swaps),
                               has_state_stream=bool(states))
            lc_state, lc_ev, lc_conf = LC.classify(lc_in)
            tr = LC.transition(chain, tok, prev_state.get(tok), lc_in, as_of)
            if tr:
                lc_rows.append(tr)
            fb = FB.analyze(swaps, launch_at, as_of, n=int(self.s.intel_early_first_buyers),
                            window_s=int(self.s.intel_early_first_window_s),
                            views=lambda w: views.get(w, FB.View(None)), member_of=member_of, funded_by=funded_by,
                            deployer=ln.deployer if ln else None) if launch_at else \
                {"available": False, "reason": "launch time unknown"}
            inds, summ = MI.detect(swaps, states, liq_ev, launch_at=launch_at, as_of=as_of, graduated_at=grad,
                                   member_of=member_of, funded_by=funded_by, classes=classes,
                                   deployer=ln.deployer if ln else None, coverage=covered)
            dep = None
            if ln and ln.deployer:
                dep = D.reputation(dep_hist.get(ln.deployer, []), launch_at or as_of, exclude_token=tok)
                bucket = (launch_at or as_of).strftime("%Y-%m-%dT%H")
                dep_rows.append({"chain": chain, "deployer": ln.deployer, "as_of": launch_at or as_of,
                                 "bucket": bucket, "version": dep["version"],
                                 "n_launches": dep["evidence"]["launches_before"],
                                 "n_known_outcomes": dep["evidence"]["known_outcomes"], "reputation": dep["reputation"],
                                 "risk": dep["risk"], "confidence": dep["confidence"],
                                 "evidence": {**dep["evidence"], "reasons": dep["reasons"]}})
            liq_now = states[-1].liq_raw if states else None
            es = SC.early_score(as_of=as_of, first_seen=launch_at or first_seen, momentum=mom, first_buyers=fb,
                                lifecycle=lc_state, liquidity_lamports=liq_now, coverage=covered)
            ind_d = [{"kind": x.kind, "status": x.status, "severity": x.severity, "confidence": x.confidence}
                     for x in inds]
            rk = SC.risk_score(ind_d, deployer=dep, summary=summ, coverage=covered)
            decision, reasons = SC.decide(es, rk, ind_d, min_score=float(self.s.intel_early_signal_min_score),
                                          max_risk=float(self.s.intel_early_max_risk))
            for x in inds:
                ind_rows.append(x.row(chain, tok, as_of))
            fb_store = {k: v for k, v in fb.items() if k != "wallets"}
            score_rows.append({
                "score_key": key("ed", chain, tok, as_of.isoformat(), es["version"]), "chain": chain,
                "token_address": tok, "as_of": as_of, "available_at": as_of, "first_detected_at": first_seen,
                "version": es["version"], "lifecycle": lc_state, "early_score": es["score"],
                "early_components": es, "features": {**mom, "lifecycle_evidence": lc_ev, "lifecycle_confidence": lc_conf},
                "first_buyers": fb_store, "risk_score": rk["score"], "risk_confidence": rk["confidence"],
                "risk": {**rk, "summary": summ}, "deployer": dep, "sm_v2_score": sm_v2.get(tok),
                "decision": decision, "reasons": reasons})
            px = next((t for t in reversed(tk) if t.price is not None), None)
            track = es["score"] is not None and (decision == "signal" or
                                                 es["score"] >= float(self.s.intel_early_signal_min_score) - NEAR_MISS)
            if track and px is not None:
                usd = await _usd(session, px.price, as_of)
                if usd is not None:
                    sid, ver = SIGNAL_STRATEGY
                    st = State.SIGNALLED if decision == "signal" else State.REJECTED
                    sig_rows.append({
                        "event_key": key(f"shadow:{sid}", ver, chain, tok, as_of.strftime("%Y-%m-%dT%H")),
                        "strategy_id": f"shadow:{sid}", "strategy_version": ver, "mode": "shadow",
                        "decision": "signalled" if decision == "signal" else "rejected", "state": State.TRACKING,
                        "state_history": path([State.DISCOVERED, State.EVALUATED, st, State.TRACKING], as_of,
                                              {State.REJECTED: ",".join(reasons)[:200]} if reasons else None),
                        "chain": chain, "token_address": tok, "symbol": "", "score": es["score"], "sample_weight": 1.0,
                        "signal_time": as_of, "entry_price_usd": usd,
                        "entry_liquidity_usd": None, "track_until": as_of + timedelta(days=7, hours=1)})
            out["signals" if decision == "signal" else "rejected"] += 1
        out["scores"] += await insert_ignore(session, EdTokenScore, score_rows, ["score_key"])
        out["indicators"] += await insert_ignore(session, EdManipulation, ind_rows, ["indicator_key"])
        out["transitions"] += await insert_ignore(session, EdLifecycleEvent, lc_rows, ["event_key"])
        await insert_ignore(session, EdDeployerSnapshot, dep_rows, ["chain", "deployer", "bucket", "version"])
        if sig_rows:
            await insert_ignore(session, SignalEvent, sig_rows, ["event_key"])
        return out

    async def ticks(self, session: Any, now: datetime) -> dict[str, int]:
        from app.intel.early.ticks import downsample_and_expire

        return await downsample_and_expire(session, self.s, now)

    # ---- loop --------------------------------------------------------------------------------------------------
    async def run_once(self, now: datetime | None = None) -> dict[str, Any]:
        from app.intel.store import acquire_lease, heartbeat, intel_slot, release_lease

        out: dict[str, Any] = {}

        async def step(name: str, fn: Callable[[Any], Awaitable[Any]]) -> None:
            t = time.monotonic()
            try:
                async with intel_slot(self.s), self.sf() as session:
                    out[name] = await fn(session)
                    await session.commit()
            except Exception as e:                 # one failing step never stops the others (or the scanner)
                log.exception("intel early step %s failed", name)
                out[name] = {"error": type(e).__name__}
            out.setdefault("_timing_s", {})[name] = round(time.monotonic() - t, 3)

        async with intel_slot(self.s), self.sf() as session:
            got = await acquire_lease(session, "early:engine:lease", self.owner,
                                      float(self.s.intel_sm_run_timeout_seconds), now=datetime.now(timezone.utc))
            await session.commit()
        if not got:
            return {"skipped": "another engine holds the lease"}
        try:
            await step("ingest", self.ingest)
            n = now or datetime.now(timezone.utc)
            await step("enrich", lambda s: self.enrich(s, n))
            await step("launches", lambda s: self.launches(s, n))
            await step("evaluate", lambda s: self.evaluate(s, n))
            await step("ticks", lambda s: self.ticks(s, n))
            out["ingestor"] = dict(self.ingestor.stats)

            async def beat(session):
                await heartbeat(session, "early:engine", last=_plain(out))
                return {"ok": True}
            await step("heartbeat", beat)
            self.last = out
            return out
        finally:
            async with intel_slot(self.s), self.sf() as session:
                await release_lease(session, "early:engine:lease", self.owner)
                await session.commit()

    async def run_forever(self) -> None:
        if not self.s.intel_early_enabled:
            return
        log.info("intel early: shadow engine on (every %ss)", self.s.intel_early_interval_seconds)
        while True:
            try:
                await asyncio.wait_for(self.run_once(), timeout=float(self.s.intel_sm_run_timeout_seconds))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("intel early pass failed")
            await asyncio.sleep(float(self.s.intel_early_interval_seconds))


# ---- helpers -----------------------------------------------------------------------------------------------------
def _coverage(gaps: list[tuple[datetime, datetime | None]], a: datetime, b: datetime) -> float:
    span = (b - a).total_seconds()
    if span <= 0:
        return 1.0
    lost = 0.0
    for s, e in gaps:
        lo, hi = max(s, a), min(e or b, b)
        if hi > lo:
            lost += (hi - lo).total_seconds()
    return round(max(0.0, 1 - lost / span), 4)


async def _wallet_views(session: Any, chain: str, wallets: list[str], t: datetime) -> tuple[dict, dict]:
    """Registry state and the latest metrics row per wallet as of t (nothing learned later)."""
    from app.intel.early.first_buyers import View
    from app.intel.sm.models import SmWalletMetrics as M
    from app.intel.sm.registry import events_for, state_at

    if not wallets:
        return {}, {}
    evs = await events_for(session, chain, wallets, until=t)
    latest: dict[str, tuple] = {}
    for i in range(0, len(wallets), 500):
        for w, at, s, c, cp, cls in (await session.execute(select(
                M.wallet, M.as_of, M.score, M.confidence, M.copyability, M.classification).where(
                M.chain == chain, M.wallet.in_(wallets[i:i + 500]), M.as_of <= t))).all():
            if w not in latest or utc(at) > latest[w][0]:
                latest[w] = (utc(at), s, c, cp, cls)
    views, classes = {}, {}
    for w in wallets:
        m = latest.get(w)
        views[w] = View(state_at(evs.get(w, []), t), *(m[1:4] if m else (None, None, None)))
        labels = ((m[4] or {}).get("labels") if m else None) or []
        classes[w] = {x.get("label") for x in labels if isinstance(x, dict)}
    return views, classes


async def _funding(session: Any, chain: str, wallets: list[str], t: datetime) -> dict[str, set[str]]:
    """Funding edges (src funded dst) that Sirb knew by t."""
    from app.intel.sm.models import SmEdge

    out: dict[str, set[str]] = defaultdict(set)
    for i in range(0, len(wallets), 500):
        for src, dst in (await session.execute(select(SmEdge.src, SmEdge.dst).where(
                SmEdge.chain == chain, SmEdge.dst.in_(wallets[i:i + 500]),
                SmEdge.kind.in_(("funding", "dev_funding")), SmEdge.available_at <= t))).all():
            out[dst].add(src)
    return dict(out)


async def _usd(session: Any, price_native: Decimal, t: datetime) -> Decimal | None:
    from app.intel.sm.sync import price_at, sol_price_series

    series = await sol_price_series(session, t - timedelta(minutes=20), t + timedelta(seconds=1))
    p = price_at(series, t) if series else None
    return price_native * Decimal(str(p)) if p else None


def _plain(v: Any) -> Any:
    from app.intel.sm.engine import _jsonable

    return _jsonable(v)


def from_settings(settings: Any, session_factory: Any, tap: Any = None, cache: Any = None) -> EarlyEngine:
    """The worker's engine. Block-time lookups go to the public SOLANA_RPC_URL only (never LIVE_RPC_URL)."""
    import httpx

    http: httpx.AsyncClient | None = None

    async def rpc(method: str, params: list[Any]) -> Any:
        nonlocal http
        if http is None:
            http = httpx.AsyncClient(timeout=httpx.Timeout(15.0), headers={"User-Agent": "alpha-scanner/0.1"})
        r = await http.post(settings.solana_rpc_url, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                                           "params": params})
        r.raise_for_status()
        body = r.json()
        if body.get("error"):
            raise RuntimeError(str(body["error"])[:200])
        return body.get("result")

    return EarlyEngine(settings, session_factory, tap, rpc=rpc, cache=cache)
