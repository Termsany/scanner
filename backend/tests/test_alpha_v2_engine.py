"""Alpha V2 engine in the research worker (Phase 8): persisted evaluations, idempotency, duplicate processing,
restart recovery, signal lifecycle, shadow outcome events, retention, the worker job, the admin API and shadow-to-live
isolation. SQLite here; tests/test_intel_pg.py runs the same seed against PostgreSQL 16."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func, select

from app.config import Settings
from app.intel.alpha import engine as AE
from app.intel.alpha.models import Av2Config, Av2Episode, Av2Evaluation, Av2PhaseTransition, Av2Regime, Av2Transition
from app.intel.capture import CycleCapture, Scored, write_capture
from app.intel.models import JobCheckpoint, PriceObservation, SignalEvent
from app.intel.sm.models import SmTokenScore
from app.intel.sm.reconstruct import WSOL
from app.models import Chain, Signal
from tests.intel_helpers import T0, metrics, run_db, scored, security

TOK = "GoodToken111111111111111111111111111111111"
WEAK = "WeakToken111111111111111111111111111111111"


def settings(**kw):
    base = {"intel_alpha_v2_enabled": True, "intel_alpha_v2_interval_seconds": 300, "intel_alpha_v2_sample_rate": 1.0,
            "intel_alpha_v2_tokens_per_pass": 50, "intel_alpha_v2_lookback_minutes": 120, "redis_url": None}
    base.update(kw)
    return Settings(_env_file=None).model_copy(update=base)


async def seed(sf, *, until=T0, minutes=60, step=5, sm_score=75.0):
    """Scanner captures every `step` minutes for two tokens (one healthy and rising slowly, one weak), SOL/USD, and a
    Smart Money V2 score for the healthy one. Everything stamped at or before `until`."""
    async with sf() as s:
        for k in range(0, minutes + 1, step):
            t = until - timedelta(minutes=minutes - k)
            good = metrics(TOK, price=1e-5 * (1 + 0.002 * k), liq=60_000.0 + 50 * k, ch_h1=6.0, ch_m5=0.5,
                           buys=150, sells=70, vol=30_000.0, dex="raydium")
            weak = metrics(WEAK, price=2e-6, liq=3_000.0, ch_h1=-40.0, ch_m5=-5.0, buys=10, sells=60, vol=500.0)
            sec = security(TOK, fetched=t - timedelta(minutes=2))
            sm_g, sc_g = scored(good, sec, hits=("w1",))
            sm_w, sc_w = scored(weak, None)
            cap = CycleCapture(cycle_id=t.isoformat(), observed_at=t,
                               candidates={(Chain.solana, TOK): {"dex_boost_latest"}, (Chain.solana, WEAK): {"gecko_new"}},
                               with_market={(Chain.solana, TOK): good, (Chain.solana, WEAK): weak}, rejected={},
                               scored=[Scored(good, sec, sm_g, sc_g, reason="below_threshold"),
                                       Scored(weak, None, sm_w, sc_w, reason="below_threshold")])
            await write_capture(s, cap, research_min_score=101, negative_rate=0.0)
            s.add(PriceObservation(chain="solana", token_address=WSOL, ts=t, interval_s=0, price_usd=Decimal("150"),
                                   source="dexscreener", ingested_at=t))
        s.add(SmTokenScore(score_key=f"sm-{until.isoformat()}", chain="solana", token_address=TOK,
                           observed_at=until - timedelta(minutes=3), available_at=until - timedelta(minutes=3),
                           version="smv2-test", v2_score=sm_score, components={},
                           accumulation={"qualified_buyers": 3, "independent_buyers": 3, "net_flow_usd": 2500.0,
                                         "selling_pressure": 0.05, "qualified_sellers": 0, "persistence_buckets": 3,
                                         "minutes_since_first_qualified_entry": 25,
                                         "qualified_buyer_wallets": ["Wa1", "Wa2", "Wa3"]}))
        await s.commit()


def _run(body):
    return run_db(body)


async def counts(sf):
    async with sf() as s:
        out = {}
        for name, m in (("evals", Av2Evaluation), ("episodes", Av2Episode), ("transitions", Av2Transition),
                        ("phases", Av2PhaseTransition), ("regimes", Av2Regime), ("configs", Av2Config),
                        ("events", SignalEvent), ("signals", Signal)):
            out[name] = (await s.execute(select(func.count()).select_from(m))).scalar()
        out["shadow_av2"] = (await s.execute(select(func.count()).select_from(SignalEvent).where(
            SignalEvent.strategy_id == "shadow:alpha_v2"))).scalar()
        return out


def test_a_pass_persists_evaluations_with_inputs_config_and_explanations():
    async def body(sf):
        await seed(sf)
        r = await AE.AlphaEngine(settings(), sf).run_once(now=T0 + timedelta(seconds=30))
        assert r["chains"]["solana"]["evaluated"] == 2, r
        c = await counts(sf)
        assert c["evals"] == 2 and c["configs"] == 1 and c["regimes"] == 1 and c["signals"] == 0
        async with sf() as s:
            evs = {e.token_address: e for e in (await s.execute(select(Av2Evaluation))).scalars()}
            g, w = evs[TOK], evs[WEAK]
            assert g.as_of == T0 or g.as_of.replace(tzinfo=None) == T0.replace(tzinfo=None)
            assert g.inputs and len(g.inputs_hash) == 64 and g.config_hash and g.versions
            assert g.live_execution is False
            assert g.explanation["decision"] == g.decision and g.reason_codes
            assert w.decision.startswith("REJECTED") or w.decision == "INSUFFICIENT_DATA"
            assert isinstance(g.price_usd, Decimal)
            # every evaluation is in the comparison population at sample rate 1, with its outcome event
            assert g.population_event_id is not None and w.population_event_id is not None
            ev = await s.get(SignalEvent, g.population_event_id)
            assert ev.mode == "shadow" and ev.strategy_id == "shadow:alpha_v2"
            hb = await s.get(JobCheckpoint, "alpha_v2:engine")
            assert hb is not None and hb.state["last"]["config_hash"] == g.config_hash
    _run(body)


def test_reruns_and_duplicate_delivery_are_idempotent():
    async def body(sf):
        await seed(sf)
        e = AE.AlphaEngine(settings(), sf)
        await e.run_once(now=T0 + timedelta(seconds=30))
        first = await counts(sf)
        await e.run_once(now=T0 + timedelta(seconds=90))                 # same pass bucket, nothing new
        r = await AE.AlphaEngine(settings(), sf).run_once(now=T0 + timedelta(seconds=120))   # "restarted" worker
        assert await counts(sf) == first
        assert r["chains"]["solana"]["skipped_unchanged"] == 2
        # the same evaluation submitted twice in one batch is stored once
        async with sf() as s:
            cfg = e.config()
            res = await e.evaluate_tokens(s, "solana", [TOK, TOK], T0 + timedelta(minutes=1), cfg,
                                          {"regime": "UNKNOWN"}, set())
            await s.commit()
        assert res["evaluated"] == 1
    _run(body)


def test_concurrent_passes_hold_one_lease():
    async def body(sf):
        await seed(sf)
        a, b = AE.AlphaEngine(settings(), sf), AE.AlphaEngine(settings(), sf)
        r1, r2 = await asyncio.gather(a.run_once(now=T0), b.run_once(now=T0))
        assert (await counts(sf))["evals"] == 2
        assert "skipped" in r1 or "skipped" in r2 or r1["chains"]["solana"]["evaluated"] + \
            r2["chains"]["solana"].get("evaluated", 0) == 2
    _run(body)


def test_new_evidence_gives_a_new_evaluation_and_the_lifecycle_moves_forward():
    async def body(sf):
        await seed(sf)
        st = settings()
        await AE.AlphaEngine(st, sf).run_once(now=T0)
        async with sf() as s:
            g = (await s.execute(select(Av2Evaluation).where(Av2Evaluation.token_address == TOK))).scalar_one()
            first_decision = g.decision
        await seed(sf, until=T0 + timedelta(minutes=10), minutes=5, step=5)
        await AE.AlphaEngine(st, sf).run_once(now=T0 + timedelta(minutes=10))
        async with sf() as s:
            n = (await s.execute(select(func.count()).select_from(Av2Evaluation).where(
                Av2Evaluation.token_address == TOK))).scalar()
            assert n == 2
            eps = (await s.execute(select(Av2Episode).where(Av2Episode.token_address == TOK))).scalars().all()
            if first_decision in ("SHADOW_ENTRY_CANDIDATE", "WATCH", "WAIT_FOR_CONFIRMATION"):
                assert len(eps) == 1 and eps[0].live_execution is False
                trs = (await s.execute(select(Av2Transition).where(Av2Transition.signal_id == eps[0].id)
                                       .order_by(Av2Transition.at, Av2Transition.id))).scalars().all()
                assert trs[0].from_status is None and trs[0].to_status == "DETECTED"
    _run(body)


def test_episodes_expire_without_new_evidence_and_are_not_reopened():
    async def body(sf):
        await seed(sf)
        st = settings()
        async with sf() as s:
            s.add(Av2Episode(chain="solana", token_address=TOK, episode=1, status="CANDIDATE",
                             created_at=T0 - timedelta(hours=2), updated_at=T0 - timedelta(hours=2),
                             expires_at=T0 - timedelta(hours=1, minutes=30), snapshot={}, live_execution=False))
            await s.commit()
        r = await AE.AlphaEngine(st, sf).run_once(now=T0)
        assert r["expired"] == 1
        async with sf() as s:
            ep = (await s.execute(select(Av2Episode).where(Av2Episode.episode == 1))).scalar_one()
            assert ep.status == "EXPIRED"
            tr = (await s.execute(select(Av2Transition).where(Av2Transition.signal_id == ep.id))).scalars().all()
            assert [t.to_status for t in tr] == ["EXPIRED"]
            # the old episode stays EXPIRED; anything new is episode 2
            assert {e.episode for e in (await s.execute(select(Av2Episode))).scalars()} <= {1, 2}
            assert ep.status == "EXPIRED"
    _run(body)


def test_point_in_time_loading_ignores_rows_from_after_as_of():
    async def body(sf):
        await seed(sf)
        async with sf() as s:                # a later, much better Smart Money score and a later signal episode
            s.add(SmTokenScore(score_key="late", chain="solana", token_address=TOK, observed_at=T0 + timedelta(hours=1),
                               available_at=T0 + timedelta(hours=1), version="x", v2_score=100.0, components={},
                               accumulation={"qualified_buyers": 50}))
            s.add(Av2Episode(chain="solana", token_address=TOK, episode=7, status="INVALIDATED",
                             created_at=T0 + timedelta(minutes=30), updated_at=T0 + timedelta(minutes=30),
                             snapshot={}, live_execution=False))
            await s.commit()
        from app.intel.alpha.load import load_contexts

        async with sf() as s:
            ctx, _ = await load_contexts(s, "solana", [TOK], T0)
        c = ctx[TOK]
        assert c.sm["v2_score"] == 75.0
        assert c.prior is None or c.prior.get("episode") != 7
        assert all(t <= T0 for t, _, _ in c.price_path)
    _run(body)


def test_stored_inputs_reproduce_the_stored_evaluation():
    async def body(sf):
        await seed(sf)
        e = AE.AlphaEngine(settings(), sf)
        await e.run_once(now=T0)
        from app.intel.alpha import evaluate as EV

        async with sf() as s:
            for row in (await s.execute(select(Av2Evaluation))).scalars():
                ctx, cnt = AE.restore_ctx(row.inputs)
                cfg = (await s.execute(select(Av2Config).where(Av2Config.config_hash == row.config_hash))).scalar_one()
                ev = EV.evaluate(ctx, {"id": cfg.config_id, "hash": cfg.config_hash, "body": cfg.body}, ctx_counts=cnt)
                assert ev["decision"] == row.decision and ev["reason_codes"] == row.reason_codes
                assert ev["opportunity"]["score"] == row.opportunity_score
                assert AE.inputs_hash(row.inputs, row.config_hash) == row.inputs_hash
    _run(body)


def test_sampling_is_deterministic_and_weighted():
    picks = [AE.sampled("solana", f"T{i}", "2026-11-01T12", 0.25) for i in range(2000)]
    assert picks == [AE.sampled("solana", f"T{i}", "2026-11-01T12", 0.25) for i in range(2000)]
    assert 0.2 < sum(picks) / len(picks) < 0.3
    assert AE.sampled("solana", "x", "h", 0.0) is False and AE.sampled("solana", "x", "h", 1.0) is True

    async def body(sf):
        await seed(sf)
        await AE.AlphaEngine(settings(intel_alpha_v2_sample_rate=0.0), sf).run_once(now=T0)
        async with sf() as s:
            evs = (await s.execute(select(Av2Evaluation))).scalars().all()
            for e in evs:
                if e.decision != "SHADOW_ENTRY_CANDIDATE":
                    assert e.population_event_id is None
    _run(body)


def test_retention_keeps_linked_evaluations():
    async def body(sf):
        await seed(sf)
        await AE.AlphaEngine(settings(intel_alpha_v2_sample_rate=0.0), sf).run_once(now=T0)
        from app.intel.retention import alpha_v2_retention

        async with sf() as s:
            before = (await s.execute(select(func.count()).select_from(Av2Evaluation))).scalar()
            linked = (await s.execute(select(func.count()).select_from(Av2Evaluation).where(
                (Av2Evaluation.signal_id.is_not(None)) | (Av2Evaluation.population_event_id.is_not(None))))).scalar()
            r = await alpha_v2_retention(s, settings(), T0 + timedelta(days=40))
            await s.commit()
            after = (await s.execute(select(func.count()).select_from(Av2Evaluation))).scalar()
        assert after == linked and r["av2_evaluations"] == before - linked
    _run(body)


def test_retention_keeps_one_evaluation_per_population_event_and_the_named_ones():
    """Phase 9: a sampled token-hour links every pass of that hour to one event; only the first is kept, plus the
    evaluations an episode or a transition names. Storage is then bounded by the retention setting."""
    from app.intel.alpha.models import Av2Episode, Av2Transition

    async def body(sf):
        await seed(sf, until=T0 + timedelta(minutes=25), minutes=85, step=1)
        e = AE.AlphaEngine(settings(intel_alpha_v2_sample_rate=1.0), sf)
        for i in range(6):                                     # six passes inside one hour
            await e.run_once(now=T0 + timedelta(minutes=5 * i, seconds=10))
        from app.intel.retention import alpha_v2_retention

        async with sf() as s:
            rows = (await s.execute(select(Av2Evaluation.id, Av2Evaluation.population_event_id))).all()
            first: dict[int, int] = {}
            for i, pe in sorted(rows):
                if pe is not None:
                    first.setdefault(pe, i)
            named = {x for (x,) in (await s.execute(select(Av2Transition.eval_id))).all() if x is not None}
            for a, b in (await s.execute(select(Av2Episode.first_eval_id, Av2Episode.last_eval_id))).all():
                named |= {a, b} - {None}
            linked = sum(1 for _, pe in rows if pe is not None)
            assert linked > len(first)                          # the same event on several passes
            await alpha_v2_retention(s, settings(), T0 + timedelta(days=40))
            await s.commit()
            left = {i for (i,) in (await s.execute(select(Av2Evaluation.id))).all()}
        assert left == set(first.values()) | named and len(left) < len(rows)

    _run(body)


def test_disabled_flag_means_no_job_work():
    from app.intel.worker import default_jobs

    st = settings(intel_alpha_v2_enabled=False)
    jobs = {j.name: j for j in default_jobs(st, None, None, None)}
    assert "alpha_v2" in jobs and jobs["alpha_v2"].enabled() is False
    assert Settings(_env_file=None).intel_alpha_v2_enabled is False


def test_worker_job_runs_the_engine():
    async def body(sf):
        await seed(sf)
        from app.intel.worker import ResearchWorker

        class Bus:
            async def get(self, k):
                return None

        st = settings()
        eng = AE.from_settings(st, sf)
        from app.intel.worker import Job

        w = ResearchWorker(st, Bus(), sf, jobs=[Job("alpha_v2", lambda: True, 300.0,
                                                     lambda: eng.run_once(now=T0))])

        async def no_throttle():
            return None
        w.throttle_reason = no_throttle
        ran = await w.run_jobs_once(now=10**9)
        assert ran == ["alpha_v2"] and w.jobs[0].failures == 0
        assert (await counts(sf))["evals"] == 2
    _run(body)


def test_shadow_results_never_reach_live_execution():
    """No V1 signals row, no live-channel publish, every row marked live_execution=False, and no trading module
    reads the Alpha V2 tables (tests/test_intel_isolation.py scans the sources)."""
    async def body(sf):
        await seed(sf)
        await AE.AlphaEngine(settings(), sf).run_once(now=T0)
        c = await counts(sf)
        assert c["signals"] == 0
        async with sf() as s:
            assert not (await s.execute(select(Av2Evaluation).where(Av2Evaluation.live_execution.is_(True)))).first()
            assert not (await s.execute(select(Av2Episode).where(Av2Episode.live_execution.is_(True)))).first()
            modes = {m for (m,) in (await s.execute(select(SignalEvent.mode).where(
                SignalEvent.strategy_id == "shadow:alpha_v2"))).all()}
            assert modes <= {"shadow"}
    _run(body)
    from pathlib import Path

    app = Path(__file__).resolve().parents[1] / "app"
    for rel in ("live.py", "paper.py", "eth_trader.py", "sniper.py", "orders.py", "curve_live.py", "scanner_worker.py",
                "telegram_alerts.py"):
        p = app / rel
        if p.exists():
            assert "intel_av2" not in p.read_text(encoding="utf-8") and "alpha.engine" not in p.read_text(
                encoding="utf-8"), rel


def test_flag_warnings_name_missing_inputs_and_switch_nothing():
    from app.intel.worker import flag_warnings

    s = settings(intel_alpha_v2_enabled=True, intel_capture_enabled=False, intel_outcomes_enabled=False,
                 intel_sm_enabled=False, intel_early_enabled=False)
    w = flag_warnings(s)
    assert any("CAPTURE" in x for x in w) and any("OUTCOMES" in x for x in w) and any("Smart Money" in x for x in w)
    assert s.intel_alpha_v2_enabled is True  # validation reports, it does not switch flags
    assert flag_warnings(settings(intel_alpha_v2_enabled=False, intel_early_enabled=False)) == []


def test_quote_evidence_is_stored_with_the_inputs_and_reproduces():
    class FakeQuotes:
        def __init__(self):
            self.asked = []

        async def quote(self, chain, token, size_sol, sizes=()):
            self.asked.append(token)
            return {"state": "OK", "at": T0.timestamp() + 10, "price_impact_pct": 0.8, "exit_price_impact_pct": 1.1,
                    "round_trip_pct": 4.0, "route_available": True, "exit_route_available": True}

    async def body(sf):
        await seed(sf)
        e = AE.AlphaEngine(settings(intel_alpha_v2_config="av2-prior-2", intel_quotes_per_pass=1), sf)
        e.quotes = FakeQuotes()
        await e.run_once(now=T0)
        assert len(e.quotes.asked) == 1                       # bounded per pass
        from app.intel.alpha import evaluate as EV

        async with sf() as s:
            rows = (await s.execute(select(Av2Evaluation))).scalars().all()
            quoted = [r for r in rows if (r.inputs["ctx"].get("quote") or {}).get("state") == "OK"]
            assert len(quoted) == 1
            row = quoted[0]
            ctx, cnt = AE.restore_ctx(row.inputs)
            cfg = (await s.execute(select(Av2Config).where(Av2Config.config_hash == row.config_hash))).scalar_one()
            ev = EV.evaluate(ctx, {"id": cfg.config_id, "hash": cfg.config_hash, "body": cfg.body}, ctx_counts=cnt)
            assert ev["decision"] == row.decision and ev["execution"]["basis"] == "quote"
            assert ev["execution"]["quote_lead_s"] == 10.0
    _run(body)


def test_compact_snapshot_encoding_is_exact_and_old_rows_still_restore():
    from app.intel.alpha.features import Ctx

    t = T0.replace(microsecond=123457)
    ctx = Ctx(chain="solana", token=TOK, as_of=T0, price_path=[(t, 1.234567890123e-8, "tick"), (T0, 2e-6, "snapshot")],
              liq_path=[(t, 5000.25)])
    snap = AE.snapshot_ctx(ctx, {"n": 1})
    assert snap["enc"] == 2 and snap["src"] == ["tick", "snapshot"]
    back, cnt = AE.restore_ctx(snap)
    assert back.price_path == ctx.price_path and back.liq_path == ctx.liq_path and cnt == {"n": 1}
    old = {"ctx": {**snap["ctx"], "price_path": [[t.isoformat(), 1.234567890123e-8, "tick"]],
                   "liq_path": [[t.isoformat(), 5000.25]]}, "counts": {}}
    assert AE.restore_ctx(old)[0].price_path == [(t, 1.234567890123e-8, "tick")]
