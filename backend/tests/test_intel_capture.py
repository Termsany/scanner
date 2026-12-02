"""Historical data engine: integrity, idempotency, duplicates, out-of-order cycles, missing data, scanner hook."""

import asyncio
from datetime import timedelta

from sqlalchemy import func, select

from app.config import Settings
from app.intel import features as F
from app.intel.capture import CaptureDispatcher, CycleCapture, Scored, build_records, sampled, write_capture
from app.intel.models import (
    CandidateObservation,
    DataQualityEvent,
    FeatureSnapshot,
    MarketRegimeSnapshot,
    SignalEvent,
    State,
)
from app.models import Chain, Signal
from tests.intel_helpers import T0, metrics, run_db, scored, security


def _cycle(t=T0, signal_id=7):
    good = metrics("GOOD1111")
    low = metrics("LOWLIQ11", liq=500.0)
    mid = metrics("MIDSCORE", ch_h1=-30.0, buys=10, sells=40)
    sec = security("GOOD1111", fetched=t - timedelta(minutes=3))
    sm_g, sc_g = scored(good, sec, hits=("w1",))
    sm_m, sc_m = scored(mid, None)
    cands = {(Chain.solana, "GOOD1111"): {"dex_boost_latest"}, (Chain.solana, "LOWLIQ11"): {"gecko_new"},
             (Chain.solana, "MIDSCORE"): {"gecko_new"}, (Chain.solana, "NOPAIR11"): {"dex_profile_latest"}}
    return CycleCapture(
        cycle_id=t.isoformat(), observed_at=t, candidates=cands,
        with_market={(Chain.solana, "GOOD1111"): good, (Chain.solana, "LOWLIQ11"): low,
                     (Chain.solana, "MIDSCORE"): mid},
        rejected={(Chain.solana, "LOWLIQ11"): "low_liquidity"},
        scored=[Scored(good, sec, sm_g, sc_g, signal_id=signal_id),
                Scored(mid, None, sm_m, sc_m, reason="below_threshold")])


def test_every_candidate_is_recorded_rejected_ones_included():
    rec = build_records(_cycle(), research_min_score=0, negative_rate=0.0, shadow=False, max_rows=100)
    by = {o["token_address"]: o for o in rec["observations"]}
    assert by["NOPAIR11"]["stage"] == "DISCOVERED" and by["NOPAIR11"]["reject_reason"] == "no_market_data"
    assert by["LOWLIQ11"]["stage"] == "REJECTED" and by["LOWLIQ11"]["reject_reason"] == "low_liquidity"
    assert by["MIDSCORE"]["stage"] == "EVALUATED" and by["MIDSCORE"]["reject_reason"] == "below_threshold"
    assert by["GOOD1111"]["signalled"] and by["GOOD1111"]["legacy_signal_id"] == 7
    # a snapshot for every candidate that had market data (the rejected one too), none invented for NOPAIR11
    assert {s["token_address"] for s in rec["snapshots"]} == {"GOOD1111", "LOWLIQ11", "MIDSCORE"}
    # V1 signal mirrored with its full lifecycle; the research event keeps decision=rejected
    ev = {e["token_address"]: e for e in rec["events"]}
    assert ev["GOOD1111"]["mode"] == "production_v1" and \
        [h["state"] for h in ev["GOOD1111"]["state_history"]] == ["DISCOVERED", "EVALUATED", "SIGNALLED", "TRACKING"]
    assert ev["MIDSCORE"]["decision"] == "rejected" and ev["MIDSCORE"]["state"] == State.TRACKING


def test_missing_values_stay_unknown_and_are_listed():
    m = metrics("X1", liq=None, created=None)
    snap = F.build_features(m, None, None, None, T0)
    f = snap["features"]
    assert f["liquidity_usd"] is None and f["token_age_minutes"] is None and f["is_honeypot"] is None
    assert {"liquidity_usd", "token_age_minutes", "is_honeypot", "smart_wallet_hits"} <= set(snap["missing_fields"])
    assert F.field_provenance(snap["provenance"], "is_honeypot")["status"] == "missing"
    assert F.field_provenance(snap["provenance"], "price_usd") == {"provider": "dexscreener",
                                                                 "fetched_at": T0.isoformat(), "status": "ok"}
    assert snap["score_total"] is None                     # no score was computed: none is invented
    nan = F.build_features(metrics("X2", vol=float("nan")), None, None, None, T0)
    assert nan["features"]["volume_h1"] is None and "volume_h1" in nan["missing_fields"]


def test_stale_security_is_flagged():
    m = metrics("S1")
    snap = F.build_features(m, security("S1", fetched=T0 - timedelta(hours=5)), None, None, T0)
    assert "is_honeypot" in snap["stale_fields"]
    p = F.field_provenance(snap["provenance"], "is_honeypot")
    assert p["status"] == "stale" and p["fetched_at"] == (T0 - timedelta(hours=5)).isoformat()
    import json
    assert len(json.dumps(snap["provenance"], separators=(",", ":"))) < 1400   # once per source, not per field


def test_capture_is_idempotent_and_counts_duplicates():
    async def body(factory):
        async with factory() as s:
            a = await write_capture(s, _cycle(), research_min_score=0, negative_rate=0.0)
            await s.commit()
            b = await write_capture(s, _cycle(), research_min_score=0, negative_rate=0.0)
            await s.commit()
            n_obs = (await s.execute(select(func.count()).select_from(CandidateObservation))).scalar()
            n_snap = (await s.execute(select(func.count()).select_from(FeatureSnapshot))).scalar()
            n_ev = (await s.execute(select(func.count()).select_from(SignalEvent))).scalar()
            dups = (await s.execute(select(func.sum(DataQualityEvent.count))
                                    .where(DataQualityEvent.kind == "duplicate"))).scalar()
            regimes = (await s.execute(select(func.count()).select_from(MarketRegimeSnapshot))).scalar()
            return a, b, n_obs, n_snap, n_ev, dups, regimes
    a, b, n_obs, n_snap, n_ev, dups, regimes = run_db(body)
    assert a["observations"] == 4 and a["snapshots"] == 3 and a["events"] == 2
    assert b["observations"] == 0 and b["snapshots"] == 0 and b["events"] == 0
    assert (n_obs, n_snap, n_ev) == (4, 3, 2)
    assert dups >= 4 and regimes == 1


def test_research_events_are_suppressed_within_the_cooldown_and_out_of_order_cycles_are_fine():
    async def body(factory):
        async with factory() as s:
            await write_capture(s, _cycle(T0 + timedelta(minutes=10), signal_id=8), research_min_score=0,
                                negative_rate=0.0, cooldown_s=3600)
            await s.commit()
            # an older cycle arrives late (out of order): its own rows are written, at their own time
            late = await write_capture(s, _cycle(T0, signal_id=7), research_min_score=0, negative_rate=0.0,
                                       cooldown_s=3600)
            await s.commit()
            # 5 minutes after: the research event for MIDSCORE is suppressed; the V1 signal (its own id) is not
            again = await write_capture(s, _cycle(T0 + timedelta(minutes=15), signal_id=9), research_min_score=0,
                                        negative_rate=0.0, cooldown_s=3600)
            await s.commit()
            times = sorted(t for (t,) in (await s.execute(select(CandidateObservation.observed_at))).all())
            return late, again, times
    late, again, times = run_db(body)
    assert late["observations"] == 4 and late["events"] == 2     # cooldown only looks back from its own time
    assert again["suppressed"] == 1 and again["events"] == 1
    assert F.utc(times[0]) == T0


def test_negative_sampling_is_deterministic_and_weighted():
    keys = [F.key("v1_research", "1", "solana", f"A{i}", "c") for i in range(4000)]
    picked = [k for k in keys if sampled(k, 0.05)]
    assert picked == [k for k in keys if sampled(k, 0.05)]
    assert 120 < len(picked) < 280
    cap = _cycle()
    rec = build_records(cap, research_min_score=101, negative_rate=1.0, shadow=False, max_rows=100)
    mids = [e for e in rec["events"] if e["token_address"] == "MIDSCORE"]
    assert mids and mids[0]["sample_weight"] == 1.0
    rec = build_records(cap, research_min_score=101, negative_rate=0.0, shadow=False, max_rows=100)
    assert not [e for e in rec["events"] if e["mode"] == "research"]


def test_filter_reason_matches_passes_filters():
    from app.scanner_worker import Scanner

    sc = Scanner.__new__(Scanner)
    sc.settings = Settings(min_liquidity_usd=10_000, min_volume_1h_usd=5_000)
    cases = [metrics("A"), metrics("B", liq=5.0), metrics("C", vol=1.0), metrics("D", price=None),
             metrics("E", price=0.0), metrics("F", symbol="USDC")]
    for m in cases:
        assert sc.passes_filters(m) == (sc.filter_reason(m) is None)
    assert [sc.filter_reason(m) for m in cases] == [None, "low_liquidity", "low_volume_h1", "no_price", "no_price",
                                                    "skip_symbol"]


def test_dispatcher_is_off_by_default_and_never_blocks():
    s = Settings()
    assert s.intel_capture_enabled is False and s.intel_outcomes_enabled is False and s.intel_shadow_enabled is False

    async def go():
        d = CaptureDispatcher(s, None)
        assert d.submit(_cycle()) is False                    # off: nothing scheduled

        gate = asyncio.Event()

        class SlowFactory:
            def __call__(self):
                return self

            async def __aenter__(self):
                await gate.wait()
                raise RuntimeError("never reached in this test")

            async def __aexit__(self, *a):
                return False

        on = Settings(intel_capture_enabled=True, intel_capture_timeout_seconds=5)
        d = CaptureDispatcher(on, SlowFactory())
        assert d.submit(_cycle()) is True
        assert d.submit(_cycle()) is False and d.dropped == 1   # one in flight: the next cycle is dropped
        gate.set()
        await d.wait()
    asyncio.run(go())


def test_capture_never_creates_live_signals():
    async def body(factory):
        async with factory() as s:
            await write_capture(s, _cycle(), research_min_score=0, negative_rate=1.0, shadow=True)
            await s.commit()
            return (await s.execute(select(func.count()).select_from(Signal))).scalar()
    assert run_db(body) == 0


def test_between_full_cycles_only_event_candidates_are_written():
    rec = build_records(_cycle(), research_min_score=0, negative_rate=0.0, shadow=False, max_rows=100, full=False)
    assert {o["token_address"] for o in rec["observations"]} == {"GOOD1111", "MIDSCORE"}   # both produce events
    assert {s["token_address"] for s in rec["snapshots"]} == {"GOOD1111", "MIDSCORE"}
    assert rec["regimes"] == []
    # inside the cooldown the research candidate has no event, so it is not written either
    rec = build_records(_cycle(), research_min_score=0, negative_rate=0.0, shadow=False, max_rows=100, full=False,
                        recent={("v1_research", "solana", "MIDSCORE")})
    assert {o["token_address"] for o in rec["observations"]} == {"GOOD1111"} and rec["suppressed"] == 1


def test_dispatcher_writes_everything_every_nth_cycle():
    async def go():
        seen = []
        on = Settings(intel_capture_enabled=True, intel_capture_every_n_cycles=3)
        d = CaptureDispatcher(on, None)

        async def fake_run(cap, full=True):
            seen.append(full)
        d._run = fake_run
        for _ in range(7):
            d.submit(_cycle())
            await d.wait()
        return seen
    assert asyncio.run(go()) == [True, False, False, True, False, False, True]


def test_price_cadence_tiers_stay_inside_horizon_tolerances():
    from app.intel.outcomes import HORIZONS, cadence_s, tolerance_s

    assert cadence_s(10) == 0 and cadence_s(2 * 3600) == 300 and cadence_s(3 * 86400) == 1800
    for _, h in HORIZONS:
        if h >= 3600:     # a horizon served by a sparser tier still has a price within its tolerance
            assert cadence_s(h - 1) <= 2 * tolerance_s(h)
