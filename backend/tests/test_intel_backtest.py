"""Backtester: determinism, costs, partial fills, failed transactions, portfolio limits, exits, dead tokens."""

from dataclasses import replace
from datetime import timedelta

import pytest

from app.intel.backtest import (
    Backtester,
    BTEvent,
    EntryRule,
    ExecutionModel,
    ExitRule,
    PortfolioRule,
    StrategyConfig,
    dataset_version,
    sensitivity,
    summarize,
)
from app.intel.outcomes import Point
from tests.intel_helpers import T0

FREE = ExecutionModel(latency_s=0, entry_delay_s=0, exit_delay_s=0, dex_fee_bps=0, priority_fee_usd=0,
                      slippage_bps=0, impact_coeff=0, fail_rate=0, apply_taxes=False,
                      network_fee_usd={"solana": 0.0})


def ev(i, prices, *, t=T0, score=80.0, liq=1_000_000.0, step=60, token=None, feats=None, sid="v1_baseline",
       gone_after=None):
    path = []
    for k, p in enumerate(prices):
        ts = t + timedelta(seconds=step * (k + 1))
        if gone_after is not None and k >= gone_after:
            path.append(Point(ts=ts, price=None, present=False))
        else:
            path.append(Point(ts=ts, price=p, liquidity=liq))
    f = {"liquidity_usd": liq, "security_providers": "rugcheck", **(feats or {})}
    return BTEvent(id=i, time=t, strategy_id=sid, chain="solana", token=token or f"T{i}", score=score,
                   entry_ref_price=1.0, features=f, path=tuple(path))


def cfg(**kw):
    base = StrategyConfig(execution=FREE, exit=ExitRule(tp_pct=50, sl_pct=20, max_hold_s=3600),
                          portfolio=PortfolioRule(size_usd=100, max_positions=10, max_exposure_usd=10_000,
                                                  max_daily_loss_usd=10_000, duplicate_window_s=0))
    return replace(base, **kw)


def test_take_profit_stop_loss_and_time_exit_without_costs():
    events = [ev(1, [1.0, 1.2, 1.6, 1.0]), ev(2, [1.0, 0.7, 2.0]), ev(3, [1.0, 1.1] + [1.1] * 70)]
    res = Backtester(cfg()).run(events)
    by = {t.event_id: t for t in res["trades"]}
    assert by[1].exit_reason == "take_profit" and by[1].exit_price == 1.6
    assert by[2].exit_reason == "stop_loss" and by[2].exit_price == 0.7
    assert by[3].exit_reason == "time"
    # no costs: net == gross exactly
    for t in res["trades"]:
        assert t.net_pnl_usd == pytest.approx(t.gross_pnl_usd)
    assert by[1].gross_pnl_usd == pytest.approx(60.0)


def test_entry_fills_after_latency_never_at_the_signal_price():
    x = replace(FREE, latency_s=30, entry_delay_s=60)
    t = Backtester(cfg(execution=x)).run([ev(1, [1.0, 2.0, 2.0, 2.0])])["trades"][0]
    assert t.entry_time == T0 + timedelta(seconds=120) and t.entry_price == 2.0   # first price after 90 s
    t = Backtester(cfg(execution=replace(FREE, fill_window_s=30))).run([ev(1, [1.0], step=600)])["trades"][0]
    assert t.status == "skipped" and t.reason == "no_fill_price"


def test_costs_make_net_worse_than_gross_and_are_reported_separately():
    x = ExecutionModel(latency_s=0, entry_delay_s=0, exit_delay_s=0, fail_rate=0)
    events = [ev(i, [1.0, 1.6], token=f"A{i}") for i in range(5)]
    s = summarize(Backtester(cfg(execution=x)).run(events), cfg(execution=x))
    assert s["gross"]["mean_pct"] == pytest.approx(60.0)
    assert s["net"]["mean_pct"] < s["gross"]["mean_pct"]
    assert s["simulated"] is True
    taxed = [ev(1, [1.0, 1.6], feats={"buy_tax": 5.0, "sell_tax": 10.0})]
    a = Backtester(cfg(execution=replace(x, apply_taxes=True))).run(taxed)["trades"][0]
    b = Backtester(cfg(execution=replace(x, apply_taxes=False))).run(taxed)["trades"][0]
    assert a.net_pnl_usd < b.net_pnl_usd and a.gross_pnl_usd == b.gross_pnl_usd


def test_price_impact_and_partial_fill_on_thin_liquidity():
    x = replace(FREE, impact_coeff=1.0, max_liquidity_frac=0.02)
    t = Backtester(cfg(execution=x)).run([ev(1, [1.0, 1.0], liq=2_000.0)])["trades"][0]
    assert t.size_usd == pytest.approx(40.0) and t.filled_frac == pytest.approx(0.4)
    assert t.net_pnl_usd < 0                                     # impact both ways on a flat price


def test_failed_transactions_are_seeded_and_cost_fees():
    x = replace(FREE, fail_rate=0.5, network_fee_usd={"solana": 0.5})
    events = [ev(i, [1.0, 1.0, 1.6, 1.6, 1.6], token=f"F{i}") for i in range(40)]
    a = Backtester(cfg(execution=x, seed=1)).run(events)
    b = Backtester(cfg(execution=x, seed=1)).run(events)
    fa = [t for t in a["trades"] if t.status == "failed"]
    assert fa and all(t.net_pnl_usd == -0.5 for t in fa)
    assert [(t.status, t.net_pnl_usd) for t in a["trades"]] == [(t.status, t.net_pnl_usd) for t in b["trades"]]


def test_runs_are_deterministic_and_dataset_versioned():
    x = ExecutionModel(fail_rate=0.2)
    events = [ev(i, [1.0, 1.0 + (i % 7) / 10, 0.8 + (i % 5) / 10], token=f"D{i}",
                 t=T0 + timedelta(minutes=i)) for i in range(60)]
    c = cfg(execution=x, seed=7)
    a, b = summarize(Backtester(c).run(events), c), summarize(Backtester(c).run(list(reversed(events))), c)
    assert a == b                                              # input order does not matter
    assert dataset_version(events) == dataset_version(list(reversed(events)))
    assert c.config_hash == cfg(execution=x, seed=7).config_hash and c.config_hash != cfg(seed=8).config_hash
    sens = sensitivity(events, c, cost_mults=(0.0, 1.0, 3.0), latency_mults=(1.0,))
    nets = [r["net_mean_pct"] for r in sens["cost"]]
    assert nets[0] > nets[1] > nets[2]                         # more cost, worse net


def test_portfolio_limits():
    same_time = [ev(i, [1.0] * 10, token=f"P{i}") for i in range(6)]
    pr = PortfolioRule(size_usd=100, max_positions=3, max_exposure_usd=10_000, max_daily_loss_usd=10_000,
                       duplicate_window_s=0)
    res = Backtester(cfg(portfolio=pr)).run(same_time)
    assert len(res["trades"]) == 3 and res["skipped"]["max_positions"] == 3
    pr = replace(pr, max_positions=10, max_exposure_usd=250)
    res = Backtester(cfg(portfolio=pr)).run(same_time)
    assert len(res["trades"]) == 2 and res["skipped"]["max_exposure"] == 4
    # daily loss: three -20 % stops = -60 USD; limit 50 -> the fourth signal that day is refused
    losers = [ev(i, [1.0, 0.7], token=f"L{i}", t=T0 + timedelta(minutes=10 * i)) for i in range(5)]
    pr = PortfolioRule(size_usd=100, max_positions=10, max_exposure_usd=10_000, max_daily_loss_usd=50,
                       duplicate_window_s=0)
    res = Backtester(cfg(portfolio=pr)).run(losers)
    assert res["skipped"].get("daily_loss", 0) >= 1
    # duplicates: the same token again within the window is suppressed
    dup = [ev(1, [1.0] * 3, token="SAME"), ev(2, [1.0] * 3, token="SAME", t=T0 + timedelta(hours=2))]
    pr = PortfolioRule(duplicate_window_s=6 * 3600)
    res = Backtester(cfg(portfolio=pr)).run(dup)
    assert len(res["trades"]) == 1 and res["skipped"]["duplicate"] == 1


def test_entry_rules_and_hard_fail():
    events = [ev(1, [1.0], score=60), ev(2, [1.0], score=90), ev(3, [1.0], sid="v1_research"),
              replace(ev(4, [1.0]), hard_fail="HONEYPOT"), ev(5, [1.0], liq=100.0)]
    c = cfg(entry=EntryRule(strategy_ids=("v1_baseline",), min_score=75, min_liquidity_usd=1_000))
    res = Backtester(c).run(events)
    assert [t.event_id for t in res["trades"]] == [2]
    assert res["skipped"] == {"score": 1, "other_stream": 1, "hard_fail": 1, "liquidity": 1}


def test_trailing_stop_and_dead_token():
    ex = ExitRule(tp_pct=None, sl_pct=50, trail_pct=20, trail_from_pct=30, max_hold_s=3600)
    t = Backtester(cfg(exit=ex)).run([ev(1, [1.0, 1.5, 2.0, 1.5, 1.4])])["trades"][0]
    assert t.exit_reason == "trailing_stop" and t.exit_price == 1.5
    t = Backtester(cfg()).run([ev(1, [1.0, 1.1, 1.1, 1.1], gone_after=2)])["trades"][0]
    assert t.exit_reason == "dead_token" and t.exit_price == 0.0 and t.net_pnl_usd == pytest.approx(-100.0)


def test_same_candle_tp_and_sl_counts_as_stop():
    c = Point(ts=T0 + timedelta(minutes=1), price=1.0, high=1.0, low=1.0)
    bar = Point(ts=T0 + timedelta(minutes=2), price=1.0, high=1.8, low=0.5, interval_s=900)
    after = Point(ts=T0 + timedelta(minutes=20), price=0.6)
    e = BTEvent(id=1, time=T0, strategy_id="v1_baseline", chain="solana", token="C", score=80, entry_ref_price=1.0,
                features={"liquidity_usd": 1e6}, path=(c, bar, after))
    t = Backtester(cfg()).run([e])["trades"][0]
    assert t.exit_reason == "stop_loss" and t.ambiguous
