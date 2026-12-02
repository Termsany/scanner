"""Smart Money V2: wallet metrics, small-sample shrinkage, decay, outliers, copyability and time resolution,
classification."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from app.intel.sm.classify import classify_wallet
from app.intel.sm.copyability import CopyCosts, CopyEntry, Tick, copy_curve, copy_return
from app.intel.sm.metrics import MIN_TRADES, trade_returns, wallet_metrics
from app.intel.sm.reconstruct import Leg, Ledger, WalletTx, classify
from app.intel.sm.scoring import score_wallet, shrink_mean
from tests.intel_helpers import T0

W = "Wa11et1111111111111111111111111111111111111"


def campaigns(returns, start=T0, gap_h=6, hold_min=30, size_sol=1.0):
    """One round trip per return (in %), SOL-quoted, exact lamports, no fees."""
    moves = []
    for i, r in enumerate(returns):
        t = start + timedelta(hours=gap_h * i)
        cost = int(size_sol * 10**9)
        back = int(cost * (1 + r / 100))
        tok = f"T{i:042d}"
        for j, (legs, nat, dt) in enumerate((([Leg(tok, 10**6, 6)], -cost, 0),
                                             ([Leg(tok, -10**6, 6)], back, hold_min))):
            moves += classify(WalletTx(chain="solana", wallet=W, tx_hash=f"s{i}_{j}",
                                       block_time=t + timedelta(minutes=dt),
                                       detected_at=t + timedelta(minutes=dt, seconds=2), fee_raw=0, native_raw=nat,
                                       legs=legs, native_usd=Decimal(100)))
    return Ledger().apply_all(moves).campaigns, moves


def test_metrics_are_exact_and_point_in_time():
    cs, _ = campaigns([50, -20, 10, -10] * 3)
    asof = T0 + timedelta(days=30)
    m = wallet_metrics(cs, asof, native_usd=lambda t: Decimal(100))
    assert m["closed_trades"] == 12 and m["independent_tokens"] == 12 and m["win_rate"] == 0.5
    assert abs(m["expectancy_pct"] - 7.5) < 1e-9
    assert abs(m["profit_factor"] - 180 / 90) < 1e-9              # 3x(50+10) / 3x(20+10), USD via lamports
    assert m["realized_net_pnl_usd"] == 90.0
    early = wallet_metrics(cs, T0 + timedelta(hours=5))           # only the first trade was closed and seen
    assert early["closed_trades"] == 1 and early["insufficient"]


def test_small_samples_are_shrunk_and_insufficient_wallets_get_no_score():
    lucky, _ = campaigns([100, 100, 100])
    steady, _ = campaigns([30] * 40)
    asof = T0 + timedelta(days=12)
    sl = score_wallet(wallet_metrics(lucky, asof), trade_returns(lucky, asof), asof)
    assert sl.score is None and sl.insufficient and MIN_TRADES > 3
    many, _ = campaigns([100] * 10)
    a = score_wallet(wallet_metrics(many, asof), trade_returns(many, asof), asof)
    b = score_wallet(wallet_metrics(steady, asof), trade_returns(steady, asof), asof)
    assert b.confidence > a.confidence and a.confidence == round(10 / 30, 4)
    assert shrink_mean([100] * 3) < shrink_mean([100] * 30) < 100


def test_one_exceptional_trade_cannot_carry_a_wallet():
    cs, _ = campaigns([5000] + [-15] * 19)
    asof = T0 + timedelta(days=10)
    m = wallet_metrics(cs, asof)
    sc = score_wallet(m, trade_returns(cs, asof), asof)
    assert m["largest_trade_share"] == 1.0 and m["expectancy_wo_best_pct"] < 0
    assert sc.dimensions["consistency"] < 0.5 and sc.score < 60      # winsorized, penalised: not "smart"


def test_performance_decays_with_inactivity():
    cs, _ = campaigns([25] * 20)
    fresh_at = T0 + timedelta(days=6)
    stale_at = T0 + timedelta(days=150)
    fresh = score_wallet(wallet_metrics(cs, fresh_at), trade_returns(cs, fresh_at), fresh_at)
    stale = score_wallet(wallet_metrics(cs, stale_at), trade_returns(cs, stale_at), stale_at)
    assert fresh.dimensions["recent_performance"] > 0.6
    assert abs(stale.dimensions["recent_performance"] - 0.5) < 0.02    # back to neutral
    assert stale.score < fresh.score


def test_copyability_is_separate_from_profitability():
    cs, _ = campaigns([40] * 20)
    asof = T0 + timedelta(days=8)
    m = wallet_metrics(cs, asof)
    hi = score_wallet(m, trade_returns(cs, asof), asof, copyability=0.9)
    lo = score_wallet(m, trade_returns(cs, asof), asof, copyability=0.05)
    assert hi.dimensions["profitability"] == lo.dimensions["profitability"]
    assert lo.score < hi.score and hi.as_dict()["calibrated"] is False


def test_minute_candles_never_answer_second_level_delays():
    e = CopyEntry(T0, T0 + timedelta(minutes=30), 20.0, 100.0, "TOK")
    minute = [Tick(T0 + timedelta(minutes=i), 1.0 + i / 100, 100_000, 60.0) for i in range(120)]
    res = copy_curve([e] * 12, {"TOK": minute})
    by = {x["delay_s"]: x for x in res["curve"]}
    for d in (1, 3, 5, 10, 20, 30):
        assert by[d]["n"] == 0 and not by[d]["supported"]               # unavailable, not interpolated
    assert by[60]["supported"] and by[120]["supported"]
    assert set(res["unsupported_delays"]) >= {1, 3, 5, 10, 20, 30}
    trades = [Tick(T0 + timedelta(seconds=s), 1.0 + s / 10_000, 100_000, 0.0) for s in range(0, 4000)]
    res2 = copy_curve([e] * 12, {"TOK": trades})
    assert all(x["supported"] for x in res2["curve"])


def test_copy_costs_delay_and_route():
    e = CopyEntry(T0, T0 + timedelta(minutes=10), None, 1_000.0, "TOK")
    flat = [Tick(T0 + timedelta(seconds=s), 1.0, 1_000_000, 0.0) for s in range(0, 1200)]
    st, r = copy_return(e, flat, 5, CopyCosts())
    assert st == "ok" and r < 0                                          # flat price: costs make it a loss
    rising = [Tick(T0 + timedelta(seconds=s), 1.0 + s / 600, 1_000_000, 0.0) for s in range(0, 1200)]
    _, r5 = copy_return(e, rising, 5, CopyCosts())
    _, r300 = copy_return(e, rising, 300, CopyCosts())
    assert r5 > r300                                                     # later copy, worse entry
    thin = [Tick(T0 + timedelta(seconds=s), 1.0, 1_000, 0.0) for s in range(0, 1200)]
    assert copy_return(e, thin, 5, CopyCosts())[0] == "no_route"


def test_classification_is_evidence_based():
    _, moves = campaigns([10] * 12, hold_min=2)
    m = wallet_metrics(Ledger().apply_all(moves).campaigns, T0 + timedelta(days=5))
    labels = classify_wallet(m, moves)
    assert any(x["label"] == "scalper" for x in labels)
    assert all({"label", "confidence", "evidence", "version"} <= set(x) for x in labels)
    infra = classify_wallet(m, moves, infra={W})
    assert infra[0]["label"] == "infrastructure" and infra[0]["confidence"] == "high"
    assert classify_wallet({}, [])[0]["label"] == "unknown"
