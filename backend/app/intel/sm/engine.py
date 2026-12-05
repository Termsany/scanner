"""Smart Money V2 shadow engine (INTEL_SM_ENABLED, off by default). One bounded pass per interval:

  1 SOL price point (for USD valuation of SOL-quoted trades)
  2 discovery (outcome-blind sample of observed candidates + V1 registry, capped)
  3 import V1 tracker trades (wallet_trades) as approximate movements; optional RPC history sync (capped, budgeted)
  4 evaluate wallets: ledger -> metrics -> copy curve -> classification -> score -> registry transition
  5 graph edges and clustering snapshot (point in time, versioned, with merge / split history)
  6 outcome attribution of tracked wallet buys
  7 shadow Smart Money Score V2 + insider indicators for new candidate snapshots, next to V1's component
Every step has its own try/except and a row cap; the engine never writes to a production table and nothing it
produces is read by the scanner's scoring, the paper engine or a live executor (tests/test_sm_isolation.py).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.intel.features import utc

log = logging.getLogger("intel.sm")

DEX_RESOLUTION_S = 30       # DexScreener point prices: provider cache; never answers a delay below this
GECKO_RESOLUTION_S = 900


async def load_moves(session: AsyncSession, chain: str, *, wallets: list[str] | None = None,
                     token: str | None = None, until: datetime | None = None, since: datetime | None = None,
                     limit: int = 200_000, tokens: list[str] | None = None) -> list[Any]:
    from app.intel.sm.models import SmWalletTx as X
    from app.intel.sm.reconstruct import movement_from_row

    q = select(X).where(X.chain == chain)
    if wallets is not None:
        q = q.where(X.wallet.in_(wallets or ["-"]))
    if token is not None:
        q = q.where(X.token_address == token)
    if tokens is not None:
        q = q.where(X.token_address.in_(tokens or ["-"]))
    if until is not None:
        q = q.where(X.detected_at <= until)
    if since is not None:
        q = q.where(X.block_time >= since)
    rows = (await session.execute(q.order_by(X.block_time, X.id).limit(limit))).scalars().all()
    return [movement_from_row(r) for r in rows]


async def ticks_for(session: AsyncSession, chain: str, tokens: list[str], start: datetime, end: datetime) -> dict:
    """Price ticks per token: on-chain trade prices of synced wallets (resolution 0) and sampled points."""
    from app.intel.models import PriceObservation as P
    from app.intel.sm.copyability import Tick
    from app.intel.sm.models import SmWalletTx as X

    out: dict[str, list[Tick]] = defaultdict(list)
    for i in range(0, len(tokens), 200):
        part = tokens[i:i + 200]
        for tok, raw, dec, q, t, src in (await session.execute(select(
                X.token_address, X.raw_amount, X.decimals, X.quote_usd, X.block_time, X.source).where(
                X.chain == chain, X.token_address.in_(part), X.kind.in_(("buy", "sell")), X.quote_usd.is_not(None),
                X.block_time >= start, X.block_time <= end))).all():
            if raw and q and src != "wallet_trades":
                out[tok].append(Tick(utc(t), float(q / (Decimal(raw) / Decimal(10) ** (dec or 0))), None, 0.0))
        for tok, ts, px, liq, iv, src in (await session.execute(select(
                P.token_address, P.ts, P.price_usd, P.liquidity_usd, P.interval_s, P.source).where(
                P.chain == chain, P.token_address.in_(part), P.ts >= start, P.ts <= end,
                P.present.is_(True)))).all():
            if px is None:
                continue
            res = GECKO_RESOLUTION_S if iv else DEX_RESOLUTION_S
            out[tok].append(Tick(utc(ts), float(px), float(liq) if liq is not None else None, float(res)))
    # Phase 5 high-resolution ticks (stream receipt time, ~1 s): make 1-20 s copy delays measurable where streamed
    from app.intel.early.ticks import copy_ticks

    for tok, v in (await copy_ticks(session, chain, tokens, start, end)).items():
        out[tok].extend(v)
    for v in out.values():
        v.sort(key=lambda x: x.ts)
    return out


async def clustering_at(session: AsyncSession, chain: str, t: datetime) -> Any:
    """The latest clustering snapshot taken at or before t (None when there is none)."""
    from app.intel.sm.cluster import Clustering
    from app.intel.sm.models import SmCluster

    last = (await session.execute(select(func.max(SmCluster.as_of)).where(
        SmCluster.chain == chain, SmCluster.as_of <= t))).scalar()
    if last is None:
        return None
    rows = (await session.execute(select(SmCluster).where(SmCluster.chain == chain,
                                                          SmCluster.as_of == last))).scalars().all()
    clusters = [{"cluster_key": r.cluster_key, "members": r.members, "size": r.size, "confidence": r.confidence,
                 "evidence": r.evidence} for r in rows if r.cluster_key != "_uncertain"]
    unc = next((r.evidence.get("uncertain", []) for r in rows if r.cluster_key == "_uncertain"), [])
    member_of = {m: c["cluster_key"] for c in clusters for m in c["members"]}
    return Clustering(utc(last), clusters, member_of, unc)


class SmartMoneyEngine:
    def __init__(self, settings: Any, session_factory: Any, *, rpc: Callable[..., Awaitable[Any]] | None = None,
                 sol_price: Callable[[], Awaitable[float | None]] | None = None, cache: Any = None,
                 early_fetch: Any = None) -> None:
        self.s = settings
        self.sf = session_factory
        self.rpc = rpc
        self.sol_price = sol_price
        self.cache = cache
        self.early_fetch = early_fetch
        self.last: dict[str, Any] = {}
        self._last_discovery: datetime | None = None
        from app.intel.sm.providers import CircuitBreaker

        self.breaker = CircuitBreaker()
        import os
        import uuid

        self.owner = f"{os.getpid()}-{uuid.uuid4().hex[:12]}"

    # ---- steps -------------------------------------------------------------------------------------------------
    async def import_tracker(self, session: AsyncSession, now: datetime) -> dict[str, int]:
        from app.intel.store import checkpoint
        from app.models import SmartWallet, WalletTrade

        cp = await checkpoint(session, "sm:import:wallet_trades")
        since = int(cp.cursor or 0)
        rows = (await session.execute(select(WalletTrade).where(WalletTrade.id > since).order_by(WalletTrade.id)
                                      .limit(self.s.intel_sm_rows_per_step))).scalars().all()
        if not rows:
            return {"trades": 0}
        src = {(str(getattr(w.chain, "value", w.chain)), w.address): getattr(w.source, "value", w.source)
               for w in (await session.execute(select(SmartWallet))).scalars().all()}
        n = await import_trade_rows(session, rows, src, now)
        cp.cursor = str(rows[-1].id)
        return {"trades": len(rows), "movements": n}

    async def evaluate_wallets(self, session: AsyncSession, now: datetime) -> dict[str, int]:
        from app.intel.sm import WALLET_SCORE_VERSION
        from app.intel.sm.models import SmWallet, SmWalletMetrics
        from app.intel.sm.registry import S, decide, transition
        from app.intel.sm.sync import sol_price_series
        from app.intel.store import insert_ignore

        ws = (await session.execute(select(SmWallet).where(SmWallet.state != S.EXCLUDED)
                                    .order_by(SmWallet.last_evaluated_at.asc().nulls_first())
                                    .limit(self.s.intel_sm_wallets_per_run))).scalars().all()
        stats = {"wallets": len(ws), "scored": 0, "transitions": 0}
        series = await sol_price_series(session, now - timedelta(days=self.s.intel_sm_history_days), now)
        from app.intel.pace import configure

        configure(self.s)
        cl_cache: dict[str, Any] = {}
        bucket = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H")     # hourly, fits String(20)
        from app.intel.pace import Pacer, offload

        pacer = Pacer.from_settings(self.s)
        batch = max(1, int(self.s.intel_batch_rows) // 10)
        infra = set(self.s.intel_sm_infra_addresses)
        for n_done, w in enumerate(ws, 1):
            moves = await load_moves(session, w.chain, wallets=[w.address], until=now)
            if w.outcome_conditioned:     # forward-only evidence for wallets picked from rallies
                fo = utc(w.first_observed_at)
                moves = [m for m in moves if m.time >= fo]
            toks = sorted({m.token for m in moves})
            ticks = await ticks_for(session, w.chain, toks, now - timedelta(days=self.s.intel_sm_history_days), now)
            if w.chain not in cl_cache:
                cl_cache[w.chain] = await clustering_at(session, w.chain, now)
            cl = cl_cache[w.chain]
            size = 1
            conf = None
            if cl is not None and w.address in cl.member_of:
                c = next(x for x in cl.clusters if x["cluster_key"] == cl.member_of[w.address])
                size, conf = c["size"], c["confidence"]
            # the CPU-heavy part runs in a worker thread so the scanner's event loop keeps running
            m, led_summary, copy, labels, sc = await offload(
                _evaluate_one, moves, dict(ticks), now, series, infra, size, conf, cl is not None)
            await insert_ignore(session, SmWalletMetrics, [{
                "chain": w.chain, "wallet": w.address, "as_of": now, "bucket": bucket,
                "score_version": WALLET_SCORE_VERSION, "n_closed": m["closed_trades"],
                "metrics": {**m, "ledger": led_summary, "copy": copy},
                "dimensions": sc.dimensions, "score": sc.score, "confidence": sc.confidence,
                "copyability": copy["copyability"], "classification": {"labels": labels}}],
                ["chain", "wallet", "bucket", "score_version"])
            stats["scored"] += 1
            d = decide(w.state, m, sc.as_dict(), labels, now)
            if d is not None:
                last_detect = max((x.detected_at for x in moves), default=None)
                if await transition(session, w, d.to_state, now, source="evaluation", reason=d.reason,
                                    evidence={"score": sc.score, "confidence": sc.confidence,
                                              "closed_trades": m["closed_trades"],
                                              "labels": [x["label"] for x in labels]},
                                    evidence_until=min(last_detect, now) if last_detect else None):
                    stats["transitions"] += 1
            w.last_score, w.last_confidence, w.last_evaluated_at = sc.score, sc.confidence, now
            w.score_version = WALLET_SCORE_VERSION
            w.classification = {"labels": labels}
            if n_done % batch == 0:          # short transactions: publish and release locks every batch
                await session.commit()
                await pacer.pause()
        return stats

    async def graph_and_clusters(self, session: AsyncSession, now: datetime) -> dict[str, int]:
        from app.intel.sm import CLUSTER_VERSION
        from app.intel.sm.cluster import cluster, diff
        from app.intel.sm.graph import build, infra_set
        from app.intel.sm.models import SmCluster, SmEdge
        from app.intel.store import insert_ignore

        stats = {"edges": 0, "clusters": 0}
        for chain in ("solana",):
            moves = await load_moves(session, chain, until=now,
                                     since=now - timedelta(days=self.s.intel_sm_graph_days),
                                     limit=self.s.intel_sm_graph_max_moves)
            from app.intel.pace import offload

            edges = (await offload(build, moves, extra_infra=self.s.intel_sm_infra_addresses)
                     )[: self.s.intel_sm_graph_max_edges]
            stats["edges"] += await insert_ignore(session, SmEdge, [e.row() for e in edges], ["edge_key"])
            stored = (await session.execute(select(SmEdge).where(
                SmEdge.chain == chain, SmEdge.available_at <= now,
                SmEdge.available_at >= now - timedelta(days=self.s.intel_sm_graph_days))
                .limit(self.s.intel_sm_graph_max_edges))).scalars().all()
            from types import SimpleNamespace

            plain = [SimpleNamespace(src=e.src, dst=e.dst, kind=e.kind, confidence=e.confidence,
                                     available_at=utc(e.available_at), evidence=e.evidence) for e in stored]
            cl = await offload(cluster, plain, now, infra_set(self.s.intel_sm_infra_addresses))
            prev = await clustering_at(session, chain, now - timedelta(seconds=1))
            changes = diff(prev.clusters if prev else [], cl.clusters)
            rows = [{"chain": chain, "algo_version": CLUSTER_VERSION, "as_of": now, "cluster_key": c["cluster_key"],
                     "size": c["size"], "members": c["members"], "confidence": c["confidence"],
                     "evidence": c["evidence"], "change": changes.get(c["cluster_key"])} for c in cl.clusters]
            rows.append({"chain": chain, "algo_version": CLUSTER_VERSION, "as_of": now, "cluster_key": "_uncertain",
                         "size": 0, "members": [], "confidence": 0.0,
                         "evidence": {"uncertain": cl.uncertain[:2000]}, "change": None})
            stats["clusters"] += max(0, await insert_ignore(session, SmCluster, rows,
                                                            ["chain", "algo_version", "as_of", "cluster_key"]) - 1)
        return stats

    async def token_scores(self, session: AsyncSession, now: datetime) -> dict[str, int]:
        """Batched: per batch of snapshots, each token's movements, the buyers' registry events and metrics are
        read once and looked up as of each snapshot's availability time. One short transaction per batch."""
        from app.intel.features import key
        from app.intel.models import FeatureSnapshot
        from app.intel.pace import Pacer
        from app.intel.sm import SM_SCORE_VERSION
        from app.intel.sm.accumulation import WalletView, accumulation, sm_score_v2
        from app.intel.sm.insider import indicators
        from app.intel.sm.models import SmInsiderSignal, SmTokenScore
        from app.intel.sm.pit import ClusterIndex, metrics_index
        from app.intel.sm.registry import events_for, state_at
        from app.intel.store import checkpoint, insert_ignore

        pacer = Pacer.from_settings(self.s)
        stats = {"snapshots": 0, "scores": 0, "insider": 0, "batches": 0}
        per = max(10, int(self.s.intel_batch_rows) // 2)
        left = int(self.s.intel_sm_rows_per_step)
        while left > 0:
            cp = await checkpoint(session, "sm:token_scores")
            since = int(cp.cursor or 0)
            snaps = (await session.execute(select(FeatureSnapshot).where(FeatureSnapshot.id > since)
                                           .order_by(FeatureSnapshot.id).limit(min(per, left)))).scalars().all()
            if not snaps:
                break
            left -= len(snaps)
            stats["snapshots"] += len(snaps)
            rows, ins = [], []
            for chain in sorted({x.chain for x in snaps}):
                group = [x for x in snaps if x.chain == chain]
                hi = max(utc(x.available_at) for x in group)
                tok_moves: dict[str, list] = defaultdict(list)
                toks = sorted({x.token_address for x in group})
                for i in range(0, len(toks), 200):            # one query per 200 tokens
                    for m in await load_moves(session, chain, tokens=toks[i:i + 200], until=hi):
                        tok_moves[m.token].append(m)
                buyers = sorted({m.wallet for ms in tok_moves.values() for m in ms})
                evs = await events_for(session, chain, buyers, until=hi)
                mets = await metrics_index(session, chain, buyers, hi)
                clusters = await ClusterIndex.load(session, chain, hi)
                for snap in group:
                    await pacer.tick()
                    t = utc(snap.available_at)
                    tok = snap.token_address
                    moves = [m for m in tok_moves[tok] if m.detected_at <= t]
                    views = {w: WalletView(state_at(evs.get(w, []), t), *(mets.get(w, t) or (None, None, None)))
                             for w in sorted({m.wallet for m in moves})}
                    cl = await clusters.at(t)
                    f = snap.features or {}
                    launch = None
                    if f.get("token_age_minutes") is not None:
                        launch = utc(snap.observed_at) - timedelta(minutes=float(f["token_age_minutes"]))
                    acc = accumulation(tok, moves, t, views, cl, launch_at=launch)
                    v2 = sm_score_v2(acc, views, data_missing=not moves)
                    comps = snap.score_components or {}
                    rows.append({"score_key": key(chain, tok, t.isoformat(), SM_SCORE_VERSION), "chain": chain,
                                 "token_address": tok, "observed_at": utc(snap.observed_at), "available_at": t,
                                 "version": SM_SCORE_VERSION, "feature_snapshot_id": snap.id,
                                 "v1_points": comps.get("smart_wallets"), "v1_hits": f.get("smart_wallet_hits"),
                                 "v2_score": v2["score"], "components": v2, "accumulation": acc,
                                 "evidence": {"txs": acc["evidence_txs"], "wallet_views": len(views)}})
                    if moves:
                        for i in indicators(tok, moves, as_of=t, launch_at=launch,
                                            member_of=cl.member_of if cl else None):
                            ins.append(i.row(chain, tok, t))
            stats["scores"] += await insert_ignore(session, SmTokenScore, rows, ["score_key"])
            stats["insider"] += await insert_ignore(session, SmInsiderSignal, ins, ["signal_key"])
            cp.cursor = str(snaps[-1].id)
            await session.commit()               # one short transaction per batch, cursor with its rows
            stats["batches"] += 1
            await pacer.pause()
        return stats

    async def copy_outcomes(self, session: AsyncSession, now: datetime) -> dict[str, int]:
        """Copy-adjusted outcome of each attributed entry at the reference delays (when the data resolves it)."""
        from app.intel.sm.copyability import REFERENCE_DELAYS, CopyCosts, CopyEntry, copy_return
        from app.intel.sm.models import SmWalletEntry

        ents = (await session.execute(select(SmWalletEntry).where(
            SmWalletEntry.copy_outcomes.is_(None), SmWalletEntry.detected_at <= now - timedelta(hours=1))
            .limit(self.s.intel_sm_rows_per_step))).scalars().all()
        from app.intel.pace import Pacer

        pacer = Pacer.from_settings(self.s)
        n = 0
        by_tok: dict[tuple[str, str], list] = defaultdict(list)
        for e in ents:
            by_tok[(e.chain, e.token_address)].append(e)
        for (chain, tok), group in by_tok.items():
            t0s = [utc(e.trade_time) or utc(e.detected_at) for e in group]
            all_ticks = (await ticks_for(session, chain, [tok], min(t0s) - timedelta(minutes=1),
                                         max(t0s) + timedelta(hours=2))).get(tok, [])
            for e, t0 in zip(group, t0s):
                await pacer.tick()
                ticks = [x for x in all_ticks if t0 - timedelta(minutes=1) <= x.ts <= t0 + timedelta(hours=2)]
                ce = CopyEntry(t0, None, None, float(e.size_usd or 100), e.token_address)
                res = {}
                for d in sorted(set(REFERENCE_DELAYS) | {1, 5, 20}):     # 1-20 s: measurable with stream ticks
                    st, r = copy_return(ce, ticks, d, CopyCosts())
                    res[str(d)] = {"status": st, "net_pct": None if r is None else round(r, 4)}
                ref = next((res[str(d)]["net_pct"] for d in REFERENCE_DELAYS if res[str(d)]["status"] == "ok"), None)
                e.copy_outcomes = {"delays": res, "reference_net_pct": ref, "horizon_s": 3600}
                n += 1
                if n % max(1, int(self.s.intel_batch_rows)) == 0:
                    await session.commit()
                    await pacer.pause()
        return {"entries": n}

    # ---- loop --------------------------------------------------------------------------------------------------
    async def run_once(self, now: datetime | None = None) -> dict[str, Any]:
        from app.intel.store import acquire_lease, intel_slot, release_lease

        now = now or datetime.now(timezone.utc)
        out: dict[str, Any] = {}

        async def step(name: str, fn: Callable[[AsyncSession], Awaitable[Any]]) -> None:
            t = time.monotonic()
            try:
                async with intel_slot(self.s), self.sf() as session:
                    out[name] = await fn(session)
                    await session.commit()
            except Exception as e:      # one failing step never stops the others (or the scanner)
                log.exception("intel sm step %s failed", name)
                out[name] = {"error": type(e).__name__}
            out.setdefault("_timing_s", {})[name] = round(time.monotonic() - t, 3)

        # one engine at a time across processes (lease on intel_job_checkpoints, expires with the run timeout)
        async with intel_slot(self.s), self.sf() as session:
            got = await acquire_lease(session, "sm:engine:lease", self.owner, self.s.intel_sm_run_timeout_seconds,
                                      now=datetime.now(timezone.utc))
            await session.commit()
        if not got:
            return {"skipped": "another engine holds the lease"}
        try:
            return await self._run(now, out, step)
        finally:
            async with intel_slot(self.s), self.sf() as session:
                await release_lease(session, "sm:engine:lease", self.owner)
                await session.commit()

    async def _run(self, now: datetime, out: dict[str, Any], step: Any) -> dict[str, Any]:
        from app.intel.sm.attribution import attribute_trades
        from app.intel.sm.discovery import discover
        from app.intel.store import checkpoint, heartbeat

        if self.sol_price is not None:
            async def sol(session):
                from app.intel.sm.sync import record_sol_price

                await record_sol_price(session, await self.sol_price(), now)
                return {"ok": True}
            await step("sol_price", sol)
        if self._last_discovery is None or now - self._last_discovery >= timedelta(
                minutes=self.s.intel_sm_discovery_interval_minutes):
            self._last_discovery = now
            await step("discovery", lambda s: discover(s, self.s, now, early_fetch=self.early_fetch))
        await step("import_tracker", lambda s: self.import_tracker(s, now))
        if self.rpc is not None and self.s.intel_sm_sync_enabled:
            await step("sync", self._sync)
        await step("evaluate", lambda s: self.evaluate_wallets(s, now))
        await step("graph", lambda s: self.graph_and_clusters(s, now))

        async def attr(session):
            from app.intel.pace import Pacer

            pacer = Pacer.from_settings(self.s)
            total: dict[str, int] = {}
            left = int(self.s.intel_sm_rows_per_step)
            while left > 0:                      # one short transaction per batch, cursor committed with it
                cp = await checkpoint(session, "sm:attribution")
                res = await attribute_trades(session, self.s, since_id=int(cp.cursor or 0),
                                             limit=min(left, int(self.s.intel_batch_rows)), now=now, pacer=pacer)
                cp.cursor = str(res["last_id"])
                await session.commit()
                for k, v in res.items():
                    if k != "last_id":
                        total[k] = total.get(k, 0) + v
                if res["trades"] == 0:
                    break
                left -= res["trades"]
                await pacer.pause()
            return total
        await step("attribution", attr)
        await step("copy_outcomes", lambda s: self.copy_outcomes(s, now))
        await step("token_scores", lambda s: self.token_scores(s, now))

        async def beat(session):
            await heartbeat(session, "sm:engine", last=_jsonable(out))
            return {"ok": True}
        await step("heartbeat", beat)
        self.last = out
        return out

    async def _sync(self, session: AsyncSession) -> dict[str, Any]:
        from app.intel.sm.models import SmWallet
        from app.intel.sm.providers import SharedBudget
        from app.intel.sm.registry import S
        from app.intel.sm.sync import WalletSync

        budget = None
        if self.cache is not None:
            budget = SharedBudget(self.cache, "solana_rpc", self.s.intel_sm_rpc_per_minute,
                                  self.s.intel_sm_rpc_scanner_reserve)
        sync = WalletSync(self.s, self.rpc, budget, self.breaker)
        ws = (await session.execute(select(SmWallet).where(SmWallet.chain == "solana", SmWallet.state.in_(
            (S.DISCOVERED, S.OBSERVING, S.CANDIDATE, S.QUALIFIED, S.TRUSTED, S.DEGRADED)))
            .order_by(SmWallet.synced_until.asc().nulls_first()).limit(self.s.intel_sm_sync_wallets_per_run))
            ).scalars().all()
        done = 0
        errors = 0
        for w in ws:
            try:
                await sync.sync_wallet(session, w.chain, w.address)
                w.synced_until = datetime.now(timezone.utc)
                done += 1
            except Exception:
                errors += 1
                if not self.breaker.allow():
                    break
        return {"wallets": done, "errors": errors, "calls": sync.calls, "refused_by_budget": sync.refused,
                "breaker": self.breaker.state}

    async def run_forever(self) -> None:
        if not self.s.intel_sm_enabled:
            return
        log.info("intel sm: shadow engine on (every %ss)", self.s.intel_sm_interval_seconds)
        while True:
            try:
                await asyncio.wait_for(self.run_once(), timeout=self.s.intel_sm_run_timeout_seconds)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("intel sm pass failed")
            await asyncio.sleep(self.s.intel_sm_interval_seconds)


def _evaluate_one(moves: list, ticks: dict, now: datetime, series: list, infra: set, size: int,
                  conf: float | None, have_clusters: bool) -> tuple:
    """One wallet's pure computation (ledger, copy curve, metrics, labels, score). Runs in a worker process."""
    from app.intel.sm.sync import price_at

    native = (lambda t: price_at(series, t)) if series else None
    from app.intel.sm.classify import classify_wallet
    from app.intel.sm.copyability import CopyEntry, copy_curve
    from app.intel.sm.metrics import trade_returns, wallet_metrics
    from app.intel.sm.reconstruct import Ledger
    from app.intel.sm.scoring import score_wallet

    led = Ledger().apply_all(moves)
    camps = led.campaigns
    entries = [CopyEntry(c.opened_at, c.closed_at, c.return_pct, float(c.entry_size_usd or 100), c.token)
               for c in camps if c.closed and c.known_cost and c.closed_detected_at <= now]
    copy = copy_curve(entries, ticks)
    m = wallet_metrics(camps, now, copy=copy, native_usd=native)
    labels = classify_wallet(m, moves, infra=infra, cluster_size=size, cluster_confidence=conf)
    sc = score_wallet(m, trade_returns(camps, now), now, copyability=copy["copyability"],
                      cluster_size=size if have_clusters else None)
    return m, _jsonable(led.summary()), copy, labels, sc


def _jsonable(v: Any) -> Any:
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, datetime):
        return v.isoformat()
    return v


def from_settings(settings: Any, session_factory: Any, cache: Any = None) -> SmartMoneyEngine:
    """The worker's engine. Research RPC calls go to the public SOLANA_RPC_URL only, never to the trading RPC
    (LIVE_RPC_URL), and through the shared budget with a scanner reserve."""
    import httpx

    http: httpx.AsyncClient | None = None

    def client() -> httpx.AsyncClient:
        nonlocal http
        if http is None:
            http = httpx.AsyncClient(timeout=httpx.Timeout(20.0), headers={"User-Agent": "alpha-scanner/0.1"})
        return http

    async def rpc(method: str, params: list[Any]) -> Any:
        r = await client().post(settings.solana_rpc_url, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                                               "params": params})
        r.raise_for_status()
        body = r.json()
        if body.get("error"):
            raise RuntimeError(str(body["error"])[:200])
        return body.get("result")

    async def sol_price() -> float | None:
        from app.intel.sm.reconstruct import WSOL

        try:
            r = await client().get(f"{settings.jupiter_api_url}/price/v3", params={"ids": WSOL})
            return float(r.json()[WSOL]["usdPrice"])
        except Exception:
            return None

    return SmartMoneyEngine(settings, session_factory, rpc=rpc if settings.intel_sm_sync_enabled else None,
                            sol_price=sol_price, cache=cache)


async def import_trade_rows(session: AsyncSession, rows: list[Any], sources: dict[tuple[str, str], str],
                            now: datetime) -> int:
    """V1 tracker trades -> Smart Money V2 movements (approximate, flagged), shared by the in-database import and the
    research-bus hand-over (`trades` stream). Idempotent: movements are keyed by tx_key, so a resent row adds nothing.
    Sirb's own trading wallets are removed again here (production already removes them before publishing)."""
    from app.intel.sm.discovery import own_wallets
    from app.intel.sm.models import SmWalletTx
    from app.intel.sm.reconstruct import from_wallet_trade, movement_rows
    from app.intel.sm.registry import ensure_wallet
    from app.intel.store import insert_ignore

    mine = await own_wallets(session)      # Sirb's own trading wallets are never research subjects
    moves = [m for m in (from_wallet_trade(r) for r in rows) if m is not None and m.wallet not in mine]
    for chain, w in {(m.chain, m.wallet) for m in moves}:
        first = min(m.detected_at for m in moves if m.wallet == w)
        await ensure_wallet(session, chain, w, source=f"v1_{sources.get((chain, w), 'tracked')}",
                            observed_at=min(first, now), outcome_conditioned=True)
    return await insert_ignore(session, SmWalletTx, movement_rows(moves), ["tx_key"])
