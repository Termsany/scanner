"""Alpha V2 research engine (Phase 8): one bounded pass per INTEL_ALPHA_V2_INTERVAL_SECONDS in the research worker
process (app.intel.worker, job "alpha_v2"). Off by default (INTEL_ALPHA_V2_ENABLED=false). Research only.

One pass:
  1. holds a database lease (one engine at a time across workers);
  2. fixes the pass time `as_of` = now floored to the interval, so a retried pass re-derives the same keys;
  3. ends active signal episodes whose time ran out (EXPIRED) even when the token has no new evidence;
  4. picks the most recent candidates (V1 capture, early discovery), skipping tokens with no evidence newer than
     their last evaluation (recorded as `skipped_unchanged`, never silently);
  5. classifies the market regime per chain (stored once per 15-minute bucket);
  6. loads point-in-time contexts, evaluates each (alpha.evaluate: pure), and stores the immutable input snapshot,
     its hash, every dimension, the gates, the ablations and the explanation. The evaluation key covers chain,
     token, as_of, config hash and module versions: a duplicate is skipped, never written twice;
  7. advances each token's signal episode (alpha.lifecycle) with append-only transitions, records market phase
     transitions, and creates shadow `intel_signal_events` (strategy shadow:alpha_v2) that the existing outcome
     engine measures: one per CANDIDATE episode, plus a deterministic hash sample of the other decisions (with
     sample_weight = 1 / rate) so V1 and V2 can be compared on the same population.

Nothing here imports trading code or can reach live execution: every row carries live_execution = False and no
trading module reads the intel_av2_* tables (tests/test_alpha_v2_engine.py checks both).
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
import uuid
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update

from app.intel.alpha import SIGNAL_STRATEGY, VERSIONS
from app.intel.alpha import config as C
from app.intel.alpha import lifecycle as L
from app.intel.alpha.features import Ctx
from app.intel.features import key, utc

log = logging.getLogger("intel.alpha_v2")

REGIME_BUCKET_S = 900
TRACKED = ("SHADOW_ENTRY_CANDIDATE",)


# ---- input snapshots ---------------------------------------------------------------------------------------------
def _plain(v: Any) -> Any:
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if isinstance(v, set):
        return sorted(_plain(x) for x in v)
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, float) and v != v:
        return None
    return v


SNAPSHOT_ENCODING = 2


def _us(t: datetime) -> int:
    """Exact UTC epoch microseconds (no float rounding)."""
    d = utc(t) - _EPOCH
    return (d.days * 86400 + d.seconds) * 1_000_000 + d.microseconds


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def snapshot_ctx(ctx: Ctx, ctx_counts: dict[str, Any]) -> dict[str, Any]:
    """The complete point-in-time input of one evaluation, JSON-safe. Encoding 2 (Phase 9) stores the two paths,
    about 80 % of the snapshot, compactly and exactly: [epoch microseconds, value, source index] with one source
    dictionary per snapshot, instead of an ISO string and a source name per point (about half the bytes)."""
    d = asdict(ctx)
    srcs: list[str] = []
    pp = []
    for t, p, src in ctx.price_path:
        if src not in srcs:
            srcs.append(src)
        pp.append([_us(t), p, srcs.index(src)])
    d["price_path"] = pp
    d["liq_path"] = [[_us(t), v] for t, v in ctx.liq_path]
    return _plain({"enc": SNAPSHOT_ENCODING, "src": srcs, "ctx": d, "counts": ctx_counts})


def _from_us(v: int) -> datetime:
    return _EPOCH + timedelta(microseconds=int(v))


def _dt(v: Any) -> datetime | None:
    return None if v is None else utc(datetime.fromisoformat(v))


def restore_ctx(snap: dict[str, Any]) -> tuple[Ctx, dict[str, Any]]:
    """Inverse of snapshot_ctx: evaluate(restore_ctx(stored)) reproduces the stored evaluation."""
    d = dict(snap["ctx"])
    for k in ("as_of", "created_at", "pool_created_at", "first_trade_at", "discovered_at", "first_smart_entry_at",
              "snapshot_at", "security_at", "early_at", "sm_at", "last_tick_at"):
        d[k] = _dt(d.get(k))
    if snap.get("enc") == SNAPSHOT_ENCODING:
        srcs = snap.get("src") or []
        d["price_path"] = [(_from_us(t), float(p), srcs[i]) for t, p, i in d.get("price_path") or []]
        d["liq_path"] = [(_from_us(t), float(v)) for t, v in d.get("liq_path") or []]
    else:                                   # encoding 1 (Phase 8 rows): ISO strings
        d["price_path"] = [(_dt(t), float(p), s) for t, p, s in d.get("price_path") or []]
        d["liq_path"] = [(_dt(t), float(v)) for t, v in d.get("liq_path") or []]
    d["gaps"] = [(_dt(a), _dt(b)) for a, b in d.get("gaps") or []]
    pr = d.get("prior")
    if pr:
        pr = dict(pr)
        for k in ("created_at", "expires_at", "terminal_at"):
            if k in pr:
                pr[k] = _dt(pr[k])
        d["prior"] = pr
    return Ctx(**d), dict(snap.get("counts") or {})


def inputs_hash(snap: dict[str, Any], config_hash: str) -> str:
    from app.intel.alpha.config import canonical

    return hashlib.sha256((canonical(snap) + "|" + config_hash + "|" + canonical(VERSIONS)).encode()).hexdigest()


def eval_key(chain: str, token: str, as_of: datetime, config_hash: str) -> str:
    return key("av2", chain, token, as_of.isoformat(), config_hash, *sorted(VERSIONS.values()))


def sampled(chain: str, token: str, bucket: str, rate: float) -> bool:
    """Deterministic sampling of non-candidate decisions for the comparison population (same answer on retries)."""
    if rate >= 1:
        return True
    if rate <= 0:
        return False
    h = int(hashlib.sha256(f"av2-sample|{chain}|{token}|{bucket}".encode()).hexdigest()[:8], 16)
    return h / 0xFFFFFFFF < rate


def _dec(v: Any) -> Decimal | None:
    from app.intel.alpha.features import num

    x = num(v)
    return None if x is None else Decimal(repr(x))


def evaluation_row(ev: dict[str, Any], snap: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    f = ev["features"]
    return {
        "eval_key": eval_key(ev["chain"], ev["token"], ev["as_of"], config["hash"]), "chain": ev["chain"],
        "token_address": ev["token"], "as_of": ev["as_of"], "available_at": ev["as_of"],
        "config_id": config["id"], "config_hash": config["hash"], "versions": dict(VERSIONS),
        "decision": ev["decision"], "phase": ev["phase"]["phase"],
        "phase_confidence": float(ev["phase"].get("confidence") or 0.0),
        "regime": (ev.get("regime") or {}).get("regime"),
        "opportunity_score": ev["opportunity"].get("score"), "smart_money_score": ev["smart_money"].get("score"),
        "entry_score": ev["entry"].get("score"), "entry_class": ev["entry"].get("class"),
        "liquidity_execution_score": ev["liquidity_execution"].get("score"),
        "execution_status": ev["execution"].get("status"), "risk_score": ev["risk"].get("score"),
        "data_confidence": float(ev["confidence"].get("value") or 0.0),
        "freshness_state": ev["freshness"].get("state"), "extension_score": ev["extension"].get("score"),
        "v1_score": None if f.get("v1_score") is None else int(f["v1_score"]),
        "early_score": f.get("early_score"), "round_trip_cost_pct": ev["execution"].get("round_trip_cost_pct"),
        "price_usd": _dec(f.get("price_now_usd")), "liquidity_usd": _dec(f.get("liquidity_usd")),
        "inputs": snap, "inputs_hash": inputs_hash(snap, config["hash"]),
        "features": _plain(f),
        "components": _plain({k: ev[k] for k in ("opportunity", "smart_money", "entry", "liquidity_execution", "risk",
                                                 "confidence", "execution", "extension", "freshness", "phase",
                                                 "detectors", "regime")}),
        "gates": _plain(ev["gates"]), "ablations": _plain(ev["ablations"]), "reason_codes": list(ev["reason_codes"]),
        "explanation": _plain(ev["explanation"]), "live_execution": False,
    }


# ---- the engine --------------------------------------------------------------------------------------------------
class AlphaEngine:
    def __init__(self, settings: Any, session_factory: Any, cache: Any = None) -> None:
        self.s = settings
        self.sf = session_factory
        self.cache = cache
        self.owner = f"av2-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.last: dict[str, Any] | None = None
        self.quotes: Any = None            # app.intel.quotes.QuoteClient when INTEL_QUOTES_ENABLED (worker only)

    def config(self) -> dict[str, Any]:
        return C.get(str(self.s.intel_alpha_v2_config), position_sol=float(self.s.intel_alpha_v2_position_sol),
                     position_usd=float(self.s.intel_alpha_v2_position_usd))

    def pass_time(self, now: datetime) -> datetime:
        step = max(1, int(self.s.intel_alpha_v2_interval_seconds))
        return datetime.fromtimestamp(int(now.timestamp()) // step * step, tz=timezone.utc)

    async def ensure_config(self, session: Any, config: dict[str, Any]) -> None:
        from app.intel.alpha.models import Av2Config
        from app.intel.store import insert_ignore

        await insert_ignore(session, Av2Config, [{
            "config_id": config["id"], "version": config["version"], "config_hash": config["hash"],
            "label": config["label"][:120], "effective_from": datetime.fromisoformat(config["effective_from"]),
            "body": config["body"]}], ["config_hash"])

    async def expire_due(self, session: Any, as_of: datetime) -> int:
        """Active episodes past expires_at end as EXPIRED, with a transition, even without new evidence."""
        from app.intel.alpha.models import Av2Episode, Av2Transition
        from app.intel.store import insert_ignore

        due = (await session.execute(select(Av2Episode).where(
            Av2Episode.status.in_(L.ACTIVE), Av2Episode.expires_at.is_not(None), Av2Episode.expires_at <= as_of)
            .limit(500))).scalars().all()
        rows = []
        for s in due:
            at = utc(s.expires_at)
            rows.append({"transition_key": key("av2tr", s.id, s.status, "EXPIRED", at.isoformat()), "signal_id": s.id,
                         "from_status": s.status, "to_status": "EXPIRED", "at": at, "eval_id": None,
                         "reasons": ["signal_ttl_s elapsed without invalidation"]})
            s.status, s.terminal_at, s.updated_at = "EXPIRED", at, at
        await insert_ignore(session, Av2Transition, rows, ["transition_key"])
        return len(rows)

    async def regime(self, session: Any, chain: str, as_of: datetime) -> dict[str, Any]:
        from app.intel.alpha import REGIME_VERSION
        from app.intel.alpha import regime as R
        from app.intel.alpha.load import regime_inputs
        from app.intel.alpha.models import Av2Regime
        from app.intel.store import insert_ignore

        b = datetime.fromtimestamp(int(as_of.timestamp()) // REGIME_BUCKET_S * REGIME_BUCKET_S, tz=timezone.utc)
        row = (await session.execute(select(Av2Regime).where(Av2Regime.chain == chain, Av2Regime.bucket_start == b,
                                                             Av2Regime.version == REGIME_VERSION))).scalar_one_or_none()
        if row is not None:
            return {"regime": row.regime, "confidence": row.confidence, "evidence": row.evidence,
                    "missing": row.missing, "version": row.version, "bucket_start": b.isoformat()}
        # the regime of a bucket is computed from data up to the bucket start (so every evaluation in the bucket
        # sees the same, point-in-time regime)
        inp = await regime_inputs(session, chain, b)
        rg = R.classify(chain=chain, as_of=b, **inp)
        await insert_ignore(session, Av2Regime, [{"chain": chain, "bucket_start": b, "version": REGIME_VERSION,
                                                  "regime": rg["regime"], "confidence": rg["confidence"],
                                                  "evidence": _plain({**rg["evidence"], "votes": rg["votes"]}),
                                                  "missing": rg["missing"]}],
                            ["chain", "bucket_start", "version"])
        return {**rg, "bucket_start": b.isoformat()}

    async def last_evaluated(self, session: Any, chain: str, tokens: list[str], config_hash: str
                             ) -> dict[str, datetime]:
        from sqlalchemy import func

        from app.intel.alpha.models import Av2Evaluation

        out: dict[str, datetime] = {}
        for i in range(0, len(tokens), 200):
            for tok, at in (await session.execute(select(Av2Evaluation.token_address, func.max(Av2Evaluation.as_of))
                                                  .where(Av2Evaluation.chain == chain,
                                                         Av2Evaluation.token_address.in_(tokens[i:i + 200]),
                                                         Av2Evaluation.config_hash == config_hash)
                                                  .group_by(Av2Evaluation.token_address))).all():
                out[tok] = utc(at)
        return out

    async def evaluate_tokens(self, session: Any, chain: str, tokens: list[str], as_of: datetime,
                              config: dict[str, Any], regime: dict[str, Any], own: set[str]) -> dict[str, int]:
        from app.intel.alpha import evaluate as EV
        from app.intel.alpha.load import load_contexts
        from app.intel.alpha.models import Av2Evaluation
        from app.intel.store import insert_ignore

        out = {"evaluated": 0, "duplicates": 0, "errors": 0}
        if not tokens:
            return out
        ctxs, counts = await load_contexts(session, chain, tokens, as_of)
        keys = {t: eval_key(chain, t, as_of, config["hash"]) for t in tokens}
        existing = set((await session.execute(select(Av2Evaluation.eval_key).where(
            Av2Evaluation.eval_key.in_(list(keys.values()))))).scalars().all())
        rows, evs = [], {}
        if self.quotes is not None and chain == "solana":
            # read-only quotes for the first tokens of the pass (bounded; each entry + exit takes budget slots).
            # The quote is part of the stored input snapshot, so the evaluation stays reproducible.
            todo = [t for t in tokens if keys[t] not in existing][:max(0, int(self.s.intel_quotes_per_pass))]
            out["quotes"] = 0
            for tok in todo:
                try:
                    q = await self.quotes.quote(chain, tok, float(config["body"]["execution"]["position_sol"]))
                except Exception:          # a quote failure is an UNAVAILABLE quote, never a failed pass
                    log.debug("quote failed for %s", tok, exc_info=True)
                    q = {"state": "UNAVAILABLE", "at": None}
                if q.get("at") is not None:
                    ctxs[tok].quote = q
                out["quotes"] += 1
        for tok in tokens:
            if keys[tok] in existing:
                out["duplicates"] += 1
                continue
            ctx = ctxs[tok]
            ctx.regime = {k: regime.get(k) for k in ("regime", "confidence", "version")}
            snap = snapshot_ctx(ctx, counts.get(tok) or {})
            try:
                ev = EV.evaluate(ctx, config, own_wallets=own, ctx_counts=counts.get(tok) or {})
            except Exception:              # one broken candidate never stops the pass (recorded below)
                log.exception("alpha v2 evaluation failed for %s %s", chain, tok)
                out["errors"] += 1
                continue
            if ev["live_execution"] is not False or ev["gates"]["live_execution"] is not False:
                raise RuntimeError("an Alpha V2 evaluation must never be marked for live execution")
            rows.append(evaluation_row(ev, snap, config))
            evs[tok] = ev
        out["evaluated"] += await insert_ignore(session, Av2Evaluation, rows, ["eval_key"])
        if not rows:
            return out
        ids = dict((await session.execute(select(Av2Evaluation.eval_key, Av2Evaluation.id).where(
            Av2Evaluation.eval_key.in_([r["eval_key"] for r in rows])))).all())
        for k, v in (await self.after_evaluation(session, chain, as_of, config, ctxs, evs, ids)).items():
            out[k] = out.get(k, 0) + v
        return out

    async def after_evaluation(self, session: Any, chain: str, as_of: datetime, config: dict[str, Any],
                               ctxs: dict[str, Ctx], evs: dict[str, dict[str, Any]], ids: dict[str, int]
                               ) -> dict[str, int]:
        """Signal lifecycle, phase transitions and shadow outcome events for newly stored evaluations."""
        from app.intel.alpha.models import Av2Evaluation, Av2PhaseTransition, Av2Episode, Av2Transition
        from app.intel.models import SignalEvent
        from app.intel.store import insert_ignore

        st = {"transitions": 0, "phase_changes": 0, "candidates": 0, "events": 0, "sampled": 0}
        ttl = float(config["body"]["freshness"]["signal_ttl_s"])
        rate = float(self.s.intel_alpha_v2_sample_rate)
        sid, ver = SIGNAL_STRATEGY
        ph_rows, ev_rows, links = [], [], {}
        for tok, ev in evs.items():
            eid = ids.get(eval_key(chain, tok, as_of, config["hash"]))
            prior = ctxs[tok].prior if (ctxs[tok].prior or {}).get("status") else None
            ph = ev["phase"]
            prev_phase = (ctxs[tok].prior or {}).get("phase")
            if prev_phase != ph["phase"]:
                ph_rows.append({"chain": chain, "token_address": tok, "from_phase": prev_phase,
                                "to_phase": ph["phase"], "at": as_of, "confidence": float(ph.get("confidence") or 0),
                                "evidence": _plain(ph.get("evidence") or []), "missing": list(ph.get("missing") or []),
                                "version": ph["version"]})
            res = L.step(prior, decision=ev["decision"], fresh=ev["freshness"], as_of=as_of, ttl_s=ttl,
                         gate_reasons=ev["gates"]["reasons"])
            signal_id = (prior or {}).get("signal_id")
            f = ev["features"]
            if res["action"] == "create":
                snap = {"price_usd": f.get("price_now_usd"), "liquidity_usd": f.get("liquidity_usd"),
                        "phase": ph["phase"], "risk": ev["risk"].get("score"),
                        "exec_status": ev["execution"].get("status"), "decision": ev["decision"]}
                await insert_ignore(session, Av2Episode, [{
                    "chain": chain, "token_address": tok, "episode": res["episode"], "status": res["status"],
                    "created_at": as_of, "updated_at": as_of, "expires_at": res["expires_at"],
                    "first_eval_id": eid, "last_eval_id": eid,
                    "candidate_at": as_of if res["status"] == "CANDIDATE" else None,
                    "snapshot": _plain(snap), "live_execution": False}], ["chain", "token_address", "episode"])
                signal_id = (await session.execute(select(Av2Episode.id).where(
                    Av2Episode.chain == chain, Av2Episode.token_address == tok,
                    Av2Episode.episode == res["episode"]))).scalar_one()
            elif res["action"] == "update" and signal_id is not None:
                vals: dict[str, Any] = {"status": res["status"], "updated_at": as_of, "last_eval_id": eid}
                if res.get("terminal"):
                    vals["terminal_at"] = as_of
                if res["status"] == "CANDIDATE":
                    vals["candidate_at"] = as_of
                await session.execute(update(Av2Episode).where(Av2Episode.id == signal_id).values(**vals))
            tr_rows = [{"transition_key": key("av2tr", signal_id, a, b, as_of.isoformat(), i), "signal_id": signal_id,
                        "from_status": a, "to_status": b, "at": as_of, "eval_id": eid, "reasons": list(r)[:10]}
                       for i, (a, b, r) in enumerate(res["transitions"])] if signal_id is not None else []
            st["transitions"] += await insert_ignore(session, Av2Transition, tr_rows, ["transition_key"])
            became_candidate = any(b == "CANDIDATE" for _, b, _ in res["transitions"])
            price = _dec(f.get("price_now_usd"))
            hour = as_of.strftime("%Y-%m-%dT%H")
            if became_candidate and price is not None:
                st["candidates"] += 1
                ek = key(f"shadow:{sid}", ver, chain, tok, "episode", res.get("episode"))
                ev_rows.append(self._event(ek, chain, tok, as_of, ev, price, "signalled", 1.0))
                links[tok] = (ek, 1.0)
            elif price is not None and sampled(chain, tok, hour, rate):
                st["sampled"] += 1
                ek = key(f"shadow:{sid}", ver, chain, tok, "sample", hour)
                w = round(1.0 / rate, 4) if rate > 0 else 1.0
                ev_rows.append(self._event(ek, chain, tok, as_of, ev, price, "rejected", w))
                links[tok] = (ek, w)
            if signal_id is not None and eid is not None:
                await session.execute(update(Av2Evaluation).where(Av2Evaluation.id == eid)
                                      .values(signal_id=signal_id))
        st["phase_changes"] += await insert_ignore(session, Av2PhaseTransition, ph_rows,
                                                   ["chain", "token_address", "at", "version"])
        if ev_rows:
            st["events"] += await insert_ignore(session, SignalEvent, ev_rows, ["event_key"])
            ev_ids = dict((await session.execute(select(SignalEvent.event_key, SignalEvent.id).where(
                SignalEvent.event_key.in_([r["event_key"] for r in ev_rows])))).all())
            for tok, (ek, w) in links.items():
                eid = ids.get(eval_key(chain, tok, as_of, config["hash"]))
                if eid is not None and ek in ev_ids:
                    await session.execute(update(Av2Evaluation).where(Av2Evaluation.id == eid).values(
                        population_event_id=ev_ids[ek], sample_weight=w))
        return st

    @staticmethod
    def _event(ek: str, chain: str, tok: str, as_of: datetime, ev: dict[str, Any], price: Decimal, decision: str,
               weight: float) -> dict[str, Any]:
        from app.intel.lifecycle import path
        from app.intel.models import State

        sid, ver = SIGNAL_STRATEGY
        st = State.SIGNALLED if decision == "signalled" else State.REJECTED
        return {"event_key": ek, "strategy_id": f"shadow:{sid}", "strategy_version": ver, "mode": "shadow",
                "decision": decision, "state": State.TRACKING,
                "state_history": path([State.DISCOVERED, State.EVALUATED, st, State.TRACKING], as_of,
                                      {st: ev["decision"][:200]}),
                "chain": chain, "token_address": tok, "symbol": "", "score": ev["opportunity"].get("score"),
                "sample_weight": weight, "signal_time": as_of, "entry_price_usd": price,
                "entry_liquidity_usd": _dec(ev["features"].get("liquidity_usd")),
                "track_until": as_of + timedelta(days=7, hours=1)}

    async def run_once(self, now: datetime | None = None) -> dict[str, Any]:
        from app.intel.alpha.load import candidates
        from app.intel.sm.discovery import own_wallets
        from app.intel.store import acquire_lease, dq, heartbeat, intel_slot, release_lease

        t0 = time.monotonic()
        now = now or datetime.now(timezone.utc)
        as_of = self.pass_time(now)
        config = self.config()
        out: dict[str, Any] = {"as_of": as_of.isoformat(), "config_hash": config["hash"], "chains": {}}
        async with intel_slot(self.s), self.sf() as session:
            got = await acquire_lease(session, "alpha_v2:engine:lease", self.owner,
                                      float(self.s.intel_sm_run_timeout_seconds), now=datetime.now(timezone.utc))
            await session.commit()
        if not got:
            return {"skipped": "another engine holds the lease"}
        try:
            async with intel_slot(self.s), self.sf() as session:
                await self.ensure_config(session, config)
                out["expired"] = await self.expire_due(session, as_of)
                await session.commit()
                own = await own_wallets(session)
                lookback = timedelta(minutes=int(self.s.intel_alpha_v2_lookback_minutes))
                picked = await candidates(session, as_of, lookback, int(self.s.intel_alpha_v2_tokens_per_pass))
            for chain, items in sorted(picked.items()):
                st = {"candidates": len(items), "skipped_unchanged": 0, "evaluated": 0, "duplicates": 0,
                      "errors": 0}
                async with intel_slot(self.s), self.sf() as session:
                    last = await self.last_evaluated(session, chain, [t for t, _ in items], config["hash"])
                    todo = [t for t, at in items if last.get(t) is None or at > last[t]]
                    st["skipped_unchanged"] = len(items) - len(todo)
                    try:
                        rg = await self.regime(session, chain, as_of)
                    except Exception:
                        log.exception("alpha v2 regime failed for %s", chain)
                        rg = {"regime": "UNKNOWN", "confidence": 0.0, "missing": ["regime inputs failed"]}
                    st["regime"] = rg.get("regime")
                    await session.commit()
                batch = max(10, int(self.s.intel_batch_rows) // 10)
                for i in range(0, len(todo), batch):
                    async with intel_slot(self.s), self.sf() as session:
                        r = await self.evaluate_tokens(session, chain, todo[i:i + batch], as_of, config, rg, own)
                        await session.commit()
                    for k, v in r.items():
                        st[k] = st.get(k, 0) + v
                out["chains"][chain] = st
            out["duration_s"] = round(time.monotonic() - t0, 3)
            async with intel_slot(self.s), self.sf() as session:
                errors = sum(c.get("errors", 0) for c in out["chains"].values())
                if errors:
                    dq(session, "alpha_v2_eval_error", provider="alpha_v2", count=errors,
                       detail={"as_of": out["as_of"]})
                await heartbeat(session, "alpha_v2:engine", last=_plain(out), config_id=config["id"],
                                config_hash=config["hash"], versions=dict(VERSIONS))
                await session.commit()
            self.last = out
            return out
        finally:
            async with intel_slot(self.s), self.sf() as session:
                await release_lease(session, "alpha_v2:engine:lease", self.owner)
                await session.commit()


def from_settings(settings: Any, session_factory: Any, cache: Any = None) -> AlphaEngine:
    """The worker's engine. It reads what the other research engines stored; its only network access is the
    optional read-only quote client (INTEL_QUOTES_ENABLED)."""
    e = AlphaEngine(settings, session_factory, cache)
    if getattr(settings, "intel_quotes_enabled", False):
        import httpx

        from app.intel.quotes import from_settings as quote_client

        e.quotes = quote_client(settings, cache, httpx.AsyncClient(headers={"User-Agent": "sirb-research/1"}))
    return e
