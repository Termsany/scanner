"""Outcomes: horizons, target-vs-stop ordering, ambiguity, missing data, dead tokens, lifecycle, survivorship."""

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.intel.lifecycle import TransitionError, path, transition
from app.intel.models import IntelSignalOutcome, PriceObservation, SignalEvent, State
from app.intel.outcomes import HORIZONS, Point, compute_horizon, due_horizons, evaluate_event, first_hits
from tests.intel_helpers import T0, run_db


def pts(*pairs, step=60, liq=50_000.0):
    return [Point(ts=T0 + timedelta(seconds=step * (i + 1)), price=p, liquidity=liq) for i, p in enumerate(pairs)]


def test_horizon_only_after_it_has_passed():
    assert due_horizons(T0, T0 + timedelta(seconds=59), set()) == []
    names = [n for n, _ in due_horizons(T0, T0 + timedelta(hours=2), set())]
    assert names == ["1m", "5m", "15m", "30m", "1h"]


def test_returns_mfe_mae_drawdown_and_time_to_peak():
    path_ = pts(1.1, 1.5, 0.9, 1.2, 1.3)
    o = compute_horizon(1.0, 50_000.0, T0, path_, 300)
    assert o["status"] == "COMPLETE"
    assert o["gross_return_pct"] == pytest.approx(30.0) and o["net_return_pct"] == pytest.approx(27.5)
    assert o["mfe_pct"] == pytest.approx(50.0) and o["mae_pct"] == pytest.approx(-10.0)
    assert o["max_drawdown_pct"] == pytest.approx(40.0)      # 1.5 -> 0.9
    assert o["time_to_peak_s"] == 120
    assert o["rug"] is False and o["sellable"] is True and o["liquidity_change_pct"] == 0.0


def test_target_before_stop_and_stop_before_target():
    up_then_down = pts(1.25, 1.0, 0.85)
    hits, tt, ts = first_hits(1.0, T0, up_then_down)
    assert hits["t20_s10"] == "target" and tt["20"] == 60 and ts["10"] == 180
    down_then_up = pts(0.85, 1.0, 1.25)
    assert first_hits(1.0, T0, down_then_up)[0]["t20_s10"] == "stop"
    assert first_hits(1.0, T0, pts(1.05, 1.02))[0]["t20_s10"] == "neither"


def test_same_candle_or_after_a_gap_is_ambiguous():
    candle = [Point(ts=T0, price=1.0, high=1.3, low=0.8, interval_s=900)]
    assert first_hits(1.0, T0, candle)[0]["t20_s10"] == "ambiguous"
    gap = [Point(ts=T0 + timedelta(minutes=30), price=1.3)]
    assert first_hits(1.0, T0, gap)[0]["t20_s10"] == "ambiguous"


def test_missing_data_is_never_a_success():
    o = compute_horizon(1.0, None, T0, pts(1.5), 3600)          # one early point, nothing near 1h
    assert o["status"] == "DATA_UNAVAILABLE" and o["gross_return_pct"] is None and o["net_return_pct"] is None
    assert o["first_hit"]["t20_s10"] == "target"                 # what WAS seen still counts...
    assert o["first_hit"]["t100_s20"] == "unknown"               # ...but nothing-hit is unknown, not "neither"
    o = compute_horizon(1.0, None, T0, [], 300)
    assert o["status"] == "DATA_UNAVAILABLE" and o["first_hit"] is None


def test_dead_token_is_a_total_loss_not_dropped():
    path_ = pts(0.9, 0.5) + [Point(ts=T0 + timedelta(minutes=3), price=None, present=False),
                             Point(ts=T0 + timedelta(minutes=4), price=None, present=False)]
    o = compute_horizon(1.0, 50_000.0, T0, path_, 900)
    assert o["status"] == "COMPLETE" and o["gross_return_pct"] == -100.0 and o["rug"] is True
    assert o["sellable"] is False and o["source"] == "vanished"
    one_miss = pts(0.9) + [Point(ts=T0 + timedelta(minutes=2), price=None, present=False)] + \
        [Point(ts=T0 + timedelta(minutes=4, seconds=50), price=0.95)]
    assert compute_horizon(1.0, None, T0, one_miss, 300)["gross_return_pct"] == pytest.approx(-5.0)


def test_liquidity_rug_and_unsellable_at_entry():
    path_ = [Point(ts=T0 + timedelta(seconds=50), price=0.95, liquidity=5_000.0)]
    o = compute_horizon(1.0, 50_000.0, T0, path_, 60)
    assert o["rug"] is True and o["liquidity_change_pct"] == pytest.approx(-90.0) and o["sellable"] is False
    o = compute_horizon(1.0, 50_000.0, T0, pts(1.0), 60, unsellable_at_entry=True)
    assert o["sellable"] is False


def test_lifecycle_transitions_are_enforced():
    class E:
        state = State.REJECTED
        state_history = []
    e = E()
    transition(e, State.TRACKING, T0)
    with pytest.raises(TransitionError):
        transition(e, State.SIGNALLED, T0)
    with pytest.raises(TransitionError):
        path([State.DISCOVERED, State.SIGNALLED], T0)
    with pytest.raises(TransitionError):
        transition(type("C", (), {"state": State.COMPLETED, "state_history": []})(), State.TRACKING, T0)


def _event(**kw):
    base = dict(event_key="e1", strategy_id="v1_baseline", strategy_version="1", mode="production_v1",
                decision="signalled", state=State.TRACKING, chain="solana", token_address="TOK", signal_time=T0,
                entry_price_usd=Decimal("1.0"), entry_liquidity_usd=Decimal("50000"),
                track_until=T0 + timedelta(days=7, hours=1))
    base.update(kw)
    return SignalEvent(**base)


def test_event_completes_with_every_horizon_and_a_dead_token_stays_in():
    async def body(factory):
        async with factory() as s:
            ev = _event()
            s.add(ev)
            for i in range(0, 60 * 24 * 8, 30):      # a point every 30 minutes for 8 days, then it vanishes
                t = T0 + timedelta(minutes=i + 1)
                gone = i > 60 * 24 * 3
                s.add(PriceObservation(chain="solana", token_address="TOK", ts=t, interval_s=0,
                                       price_usd=None if gone else Decimal("1.2"),
                                       liquidity_usd=None if gone else Decimal("50000"), present=not gone,
                                       source="t"))
            await s.commit()
            await evaluate_event(s, ev, T0 + timedelta(days=7, hours=2))
            await s.commit()
            rows = {o.horizon: o for o in (await s.execute(select(IntelSignalOutcome))).scalars()}
            return ev.state, rows
    state, rows = run_db(body)
    assert set(rows) == {n for n, _ in HORIZONS}
    assert rows["1m"].status == "COMPLETE"                          # the +1 min point sits on the horizon
    assert rows["5m"].status == "DATA_UNAVAILABLE"                  # next point at +31 min: too far from 5m
    assert rows["24h"].status == "COMPLETE" and rows["24h"].gross_return_pct == pytest.approx(20.0)
    assert rows["7d"].status == "COMPLETE" and rows["7d"].gross_return_pct == -100.0 and rows["7d"].rug
    assert state == State.EXPIRED                                   # window over with gaps: partial, labelled


def test_fully_observed_event_completes():
    async def body(factory):
        async with factory() as s:
            ev = _event()
            s.add(ev)
            for i in [*range(1, 61), *range(90, 60 * 24 * 7 + 61, 30)]:   # dense first hour, then every 30 min
                s.add(PriceObservation(chain="solana", token_address="TOK", ts=T0 + timedelta(minutes=i),
                                       interval_s=0, price_usd=Decimal("1.1"), liquidity_usd=Decimal("50000"),
                                       source="t"))
            await s.commit()
            await evaluate_event(s, ev, T0 + timedelta(days=7, hours=2))
            return ev.state
    assert run_db(body) == State.COMPLETED


def test_event_without_any_data_ends_data_unavailable():
    async def body(factory):
        async with factory() as s:
            a = _event(event_key="a")
            s.add(a)
            await s.commit()
            await evaluate_event(s, a, T0 + timedelta(days=8))
            await s.commit()
            return a.state, a.state_history[-1]["reason"]
    state, reason = run_db(body)
    assert state == State.DATA_UNAVAILABLE and "no price" in reason
