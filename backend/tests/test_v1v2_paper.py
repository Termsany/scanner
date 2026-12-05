"""V1 vs Alpha V2 shadow paper portfolios (app.intel.paper_compare) and the bounded balanced_v2 research profile.

What these pin down: identical conditions for the primary arms, frozen rules, no fill before a signal was available,
fixed outcome labels, the 5-position cap, matched-opportunity and coverage counts, no comparative claim on a small
sample, partial-V2 labelling, point-in-time regimes, and that nothing here can reach trading code.
"""

import ast
from datetime import timedelta
from pathlib import Path

import pytest

from app.intel import guard as G
from app.intel import paper_compare as pc
from app.intel.backtest import BTEvent
from app.intel.outcomes import Point
from tests.intel_helpers import T0

SOL = "solana"


@pytest.fixture(autouse=True)
def _no_random_tx_failures(monkeypatch):
    """The frozen 3 % failed-transaction rate is seeded; these tests pin the rules, so no draw fails unless a test
    asks for it (test_failed_entry_transaction_is_not_a_signal_label)."""
    monkeypatch.setattr(pc.Backtester, "_fails", lambda self: False)


def ev(i, prices, *, t=T0, sid="v1_baseline", token=None, score=80.0, liq=2_000_000.0, step=60, start_s=60):
    path = tuple(Point(ts=t + timedelta(seconds=start_s + step * k), price=p, liquidity=liq)
                 for k, p in enumerate(prices))
    return BTEvent(id=i, time=t, strategy_id=sid, chain=SOL, token=token or f"T{i}", score=score,
                   entry_ref_price=prices[0] if prices else None, features={"liquidity_usd": liq}, path=path)


def run(events_a=(), events_b=(), days=1.0, regimes=(), as_of=None):
    evs = {"A_v1": list(events_a), "B_v2": list(events_b), "B_v2_exit": list(events_b)}
    return pc.compare(evs, list(regimes), {}, days_observed=days, as_of=as_of)


# ---- frozen, identical conditions -----------------------------------------------------------------------------------
def test_primary_arms_differ_only_in_their_signal_stream():
    a, b, c = (pc.arm_config(k) for k in ("A_v1", "B_v2", "B_v2_exit"))
    assert a.portfolio == b.portfolio == c.portfolio and a.execution == b.execution == c.execution
    assert a.exit == b.exit and c.exit != b.exit                     # the V2-specific exit policy is secondary only
    assert a.entry.strategy_ids == ("v1_baseline",) and b.entry.strategy_ids == ("shadow:alpha_v2",)
    assert a.entry.chains == b.entry.chains == (SOL,) and a.seed == b.seed
    p = a.portfolio
    assert (p.starting_equity_usd, p.size_usd, p.max_positions) == (1000.0, 50.0, 5)
    assert pc.EXPERIMENT["arms"]["B_v2_exit"]["role"] == "secondary"


def test_rules_are_frozen_by_hash():
    assert pc.EXPERIMENT_HASH == pc.hashlib.sha256(pc._canon(pc.EXPERIMENT).encode()).hexdigest()[:16]
    assert pc.arm_config("A_v1").version == pc.EXPERIMENT_HASH
    # the experiment's labels and evidence thresholds are part of what is hashed
    assert {"labels", "min_independent_per_arm", "min_days"} <= set(pc.EXPERIMENT)


# ---- look-ahead ---------------------------------------------------------------------------------------------------
def test_v2_signal_is_moved_to_when_it_became_available_and_earlier_prices_are_dropped():
    e = ev(1, [1.0, 1.0, 5.0, 5.0, 5.0], sid="shadow:alpha_v2", step=60, start_s=60)
    available = T0 + timedelta(seconds=150)                          # evaluation stored after the 1st and 2nd price
    moved, lag = pc.at_availability(e, available)
    assert lag == 150 and moved.time == available
    assert all(p.ts > available for p in moved.path) and moved.path[0].price == 5.0
    r = run(events_b=[moved])
    row = r["rows"]["B_v2"][0]
    assert row["entry_price"] == 5.0                                 # never the price seen before availability
    assert row["entry_time"] >= available + timedelta(seconds=5)     # latency 2 s + entry delay 3 s
    same, lag0 = pc.at_availability(e, T0 - timedelta(seconds=1))
    assert same is e and lag0 == 0.0


# ---- labels and portfolio limits -----------------------------------------------------------------------------------
def test_outcome_labels_follow_the_frozen_rules():
    win = ev(1, [1.0, 2.0, 2.0])                    # +100 % -> take profit at +50 % rule (price path crosses 1.5)
    loss = ev(2, [1.0, 0.5, 0.5])                   # stop loss
    untradeable = ev(3, [])                         # no price after the signal: cannot fill
    r = run(events_a=[win, loss, untradeable])
    lab = {row["event_id"]: row["label"] for row in r["rows"]["A_v1"]}
    assert lab == {1: "TP", 2: "FP", 3: "FP"}
    assert r["rows"]["A_v1"][2]["reason"] == "no_fill_price"
    a = r["arms"]["A_v1"]
    assert a["labelled"] == 3 and a["false_positive_rate"] == round(2 / 3, 4)


def test_at_most_five_positions_and_skips_by_limit_are_not_labelled():
    many = [ev(i, [1.0] * 30) for i in range(1, 8)]                 # seven simultaneous signals, flat prices
    r = run(events_a=many)
    a = r["arms"]["A_v1"]
    # the 5 x $50 exposure ceiling or the 5-position cap (whichever the simulator meets first) stops the rest
    assert a["trades_opened"] == 5 and sum(a["skipped"].get(k, 0) for k in ("max_positions", "max_exposure")) == 2
    assert len(r["rows"]["A_v1"]) == 5                               # limit skips create no trade row, no label


def test_failed_entry_transaction_is_not_a_signal_label(monkeypatch):
    monkeypatch.setattr(pc.Backtester, "_fails", lambda self: True)
    r = run(events_a=[ev(1, [1.0, 1.0])])
    assert r["rows"]["A_v1"][0]["status"] == "failed" and r["rows"]["A_v1"][0]["label"] is None


def test_a_report_never_sees_prices_after_its_own_time_and_keeps_such_positions_open():
    e = ev(1, [1.0, 1.1, 1.2, 3.0])                                  # +200 % only at minute 4
    as_of = T0 + timedelta(seconds=200)                              # report computed after the 3rd price
    r = run(events_a=[e], as_of=as_of)
    row = r["rows"]["A_v1"][0]
    assert row["open"] and row["label"] is None                      # no take-profit: that price is in the future
    assert row["exit_price"] == 1.2                                  # marked at the last price known at as_of
    a = r["arms"]["A_v1"]
    assert a["trades_open_marked"] == 1 and a["trades_closed"] == 0 and a["labelled"] == 0
    assert a["realized_net_usd"] == 0 and a["unrealized_net_usd"] == round(row["net_pnl_usd"], 4)
    later = run(events_a=[e], as_of=T0 + timedelta(days=2))["rows"]["A_v1"][0]
    assert not later["open"] and later["reason"].startswith("take_profit") and later["label"] == "TP"


def test_mfe_and_mae_come_from_the_path_between_entry_and_exit():
    r = run(events_a=[ev(1, [1.0, 1.3, 0.9, 1.6])])                  # TP at 1.6 (>= +50 %)
    row = r["rows"]["A_v1"][0]
    assert row["mfe_pct"] == 60.0 and row["mae_pct"] == -10.0


# ---- comparison ----------------------------------------------------------------------------------------------------
def test_matched_opportunities_and_discovery_coverage():
    a = [ev(1, [1.0, 2.0], token="X"), ev(2, [1.0, 0.5], token="ONLY_A")]
    b = [ev(11, [1.0, 2.0], token="X", sid="shadow:alpha_v2", t=T0 - timedelta(minutes=10)),
         ev(12, [1.0, 2.0], token="ONLY_B", sid="shadow:alpha_v2"),
         ev(13, [1.0, 2.0], token="FAR", sid="shadow:alpha_v2", t=T0 + timedelta(hours=5))]
    a.append(ev(3, [1.0, 2.0], token="FAR"))
    m = run(events_a=a, events_b=b)["matched"]
    assert (m["tokens_both"], m["matched_pairs"], m["only_a"], m["only_b"]) == (2, 1, 1, 1)
    assert m["v2_lead_s"]["p50"] == 600.0                            # V2 signalled 10 minutes earlier
    assert m["paired_filled"] == 1


def test_no_comparative_claim_on_a_small_or_short_sample():
    a = [ev(i, [1.0, 0.5]) for i in range(1, 6)]
    b = [ev(100 + i, [1.0, 2.0], sid="shadow:alpha_v2") for i in range(1, 6)]
    r = run(events_a=a, events_b=b, days=30)
    assert r["evidence_sufficient"] is False and r["verdict"].startswith("insufficient evidence")
    assert "superior" not in r["verdict"].lower()


def test_effective_sample_counts_tokens_not_trades():
    e = pc.effective_n(["A", "A", "A", "B"], [1, 1, 1, 0])
    assert e["n"] == 4 and e["tokens"] == 2 and e["ess_floor"] == 2
    assert e["ess"] <= e["n"]
    single = pc.effective_n(["A", "A"], [1, 0])                      # ICC not estimable: assume full dependence
    assert single["icc"] is None and single["ess"] == 1.0


def test_regime_is_point_in_time():
    pts = [pc.RegimePoint(at=T0 - timedelta(minutes=5), bucket_start=T0 - timedelta(hours=1), regime="RISK_ON"),
           pc.RegimePoint(at=T0 + timedelta(minutes=1), bucket_start=T0, regime="RISK_OFF")]   # computed after T0
    assert pc.regime_at(pts, T0) == "RISK_ON"
    assert pc.regime_at(pts, T0 - timedelta(hours=2)) == "UNAVAILABLE"


# ---- engines and partial V2 ----------------------------------------------------------------------------------------
def test_engine_status_is_measured_never_filled_in_and_names_switched_off_engines():
    evals = [{"smart_money_score": None, "early_score": 40.0, "entry_score": 55.0, "risk_score": 30.0,
              "liquidity_execution_score": 70.0, "regime": "UNKNOWN" if i % 2 else "RISK_ON",
              "opportunity_score": 60.0, "execution_status": "estimate", "data_confidence": 0.6} for i in range(10)]
    st = pc.engine_status(evals, "balanced_v2")
    assert st["smart_money_v2"]["state"] == "unavailable" and st["smart_money_v2"]["missing_rate"] == 1.0
    assert st["early_discovery"]["state"] == "available" and st["entry_timing"]["state"] == "available"
    assert st["market_regime"]["state"] == "warming_up"
    assert st["execution_basis"] == {"estimate": 10} and st["partial"] == G.PARTIAL_PROFILES["balanced_v2"]
    off = pc.engine_status(evals, "minimal")                         # a profile without Smart Money / early
    assert off["smart_money_v2"]["state"] == off["early_discovery"]["state"] == "unavailable (off in profile)"
    assert pc.engine_status([], None)["alpha_scoring_v2"]["state"] == "no_evaluations"


def test_markdown_report_states_partial_v2_and_the_verdict():
    r = run(events_a=[ev(1, [1.0, 2.0])], events_b=[ev(2, [1.0, 2.0], sid="shadow:alpha_v2")])
    r.pop("rows")
    rep = {"experiment": pc.EXPERIMENT_ID, "experiment_hash": pc.EXPERIMENT_HASH,
           "partial_v2": G.PARTIAL_PROFILES["balanced_v2"],
           "window": {"start": T0.isoformat(), "end": (T0 + timedelta(days=1)).isoformat(), "days": 1.0},
           "engines": pc.engine_status([], "balanced_v2"), **r}
    md = pc.markdown(rep)
    assert "Partial V2" in md and "insufficient evidence" in md and pc.EXPERIMENT_HASH in md


# ---- the bounded research profile ----------------------------------------------------------------------------------
def test_balanced_v2_is_balanced_plus_bounded_alpha_v2_and_sheds_v2_first():
    assert G.allowed_set("balanced_v2", 0) == ["capture", "gaps", "outcomes", "smart_money", "early", "alpha_v2",
                                               "maintenance"]                         # no backtests
    assert G.allowed_set("balanced_v2", 1) == ["capture", "gaps", "outcomes", "maintenance"]   # SHED drops 4-6
    assert G.allowed_set("balanced_v2", 3) == ["gaps"]
    s, b = G.profile_settings("balanced_v2"), G.profile_settings("balanced")
    assert s["intel_alpha_v2_enabled"] is True and s["intel_quotes_enabled"] is False
    assert s["intel_sm_sync_enabled"] is False and s["intel_worker_profile"] == b["intel_worker_profile"]
    assert (s["intel_alpha_v2_tokens_per_pass"], s["intel_alpha_v2_sample_rate"],
            s["intel_alpha_v2_retention_days"]) == (15, 0.05, 3)
    # storage is paid for by shorter snapshot and tick-bar retention, never by a looser guard threshold
    assert s["intel_retention_days"] < b["intel_retention_days"]
    assert s["intel_tick_bar_retention_days"] < b["intel_tick_bar_retention_days"]
    for k in ("intel_capture_max_per_cycle", "intel_outcome_requests_per_minute", "intel_outcome_max_tokens",
              "intel_tick_max_per_minute", "intel_retention_signal_days", "intel_discovery_rpc_per_minute"):
        assert s[k] == b[k]
    assert "balanced_v2" in G.PARTIAL_PROFILES
    assert G.LEVEL_MAX_PRIORITY == {0: 7, 1: 3, 2: 2, 3: 0}                # guard levels unchanged


def test_preflight_knows_the_new_profile():
    src = (Path(__file__).resolve().parents[2] / "deploy/research/research_preflight.py").read_text(encoding="utf-8")
    assert '"balanced_v2"' in src


def test_paper_compare_cannot_reach_trading_code():
    src = Path(pc.__file__).read_text(encoding="utf-8")
    mods = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
        elif isinstance(node, ast.Import):
            mods.update(a.name for a in node.names)
    banned = ("app.live", "app.orders", "app.eth_trader", "app.paper", "app.curve", "app.sniper", "app.grad",
              "app.intel.quotes", "solders", "solana", "web3", "httpx")
    assert not [m for m in mods if any(m == b or m.startswith(b + ".") for b in banned)]


# ---- end to end over the research database (SQLite) --------------------------------------------------------------
def test_report_from_real_alpha_v2_evaluations_reads_point_in_time_and_writes_nothing():
    from decimal import Decimal

    from sqlalchemy import func, select

    from app.intel.alpha import engine as AE
    from app.intel.alpha.models import Av2Evaluation
    from app.intel.models import PriceObservation, SignalEvent
    from tests.intel_helpers import run_db
    from tests.test_alpha_v2_engine import TOK, seed, settings

    async def body(sf):
        await seed(sf)
        await AE.AlphaEngine(settings(), sf).run_once(now=T0 + timedelta(seconds=30))
        async with sf() as s:
            # mark the V2 population event of the healthy token as a candidate so arm B has one signal, and give V1
            # its own signal on the same token; then prices after T0 (one before the V2 evaluation was available)
            ev = (await s.execute(select(SignalEvent).where(SignalEvent.strategy_id == "shadow:alpha_v2",
                                                            SignalEvent.token_address == TOK))).scalar_one()
            ev.decision = "signalled"
            s.add(SignalEvent(event_key="v1-" + TOK, strategy_id="v1_baseline", strategy_version="1.0.0",
                              mode="production_v1", decision="signalled", state="tracking", chain="solana",
                              token_address=TOK, score=82.0, signal_time=T0 - timedelta(minutes=20),
                              entry_price_usd=Decimal("0.0000101")))
            for k in range(1, 40):
                s.add(PriceObservation(chain="solana", token_address=TOK, ts=T0 - timedelta(minutes=19) + timedelta(
                    minutes=k), interval_s=60, price_usd=Decimal("0.0000101") * (1 + Decimal(k) / 100),
                    liquidity_usd=Decimal("60000"), source="dexscreener", ingested_at=T0))
            await s.commit()
        async with sf() as s:
            before = {m.__tablename__: (await s.execute(select(func.count()).select_from(m))).scalar()
                      for m in (SignalEvent, Av2Evaluation, PriceObservation)}
            avail = (await s.execute(select(func.min(Av2Evaluation.available_at)).where(
                Av2Evaluation.population_event_id == ev.id))).scalar()
            rep = await pc.report(s, T0 - timedelta(hours=1), T0 + timedelta(minutes=15), profile="minimal")
            await s.rollback()
            after = {m.__tablename__: (await s.execute(select(func.count()).select_from(m))).scalar()
                     for m in (SignalEvent, Av2Evaluation, PriceObservation)}
        return rep, before, after, avail

    rep, before, after, avail = run_db(body)
    assert before == after                                            # read-only
    assert rep["experiment_hash"] == pc.EXPERIMENT_HASH and rep["partial_v2"] is None
    assert rep["candidates"]["v2_evaluations"] == 2 and rep["candidates"]["v2_candidates"] == 1
    assert rep["candidates"]["v1_signalled"] == 1
    b = [t for t in rep["trades"]["B_v2"]]
    assert len(b) == 1 and b[0]["status"] == "filled"
    av = avail if avail.tzinfo else avail.replace(tzinfo=T0.tzinfo)
    assert b[0]["entry_time"] >= av + timedelta(seconds=5)           # never before the evaluation existed
    assert b[0]["open"] is True                                       # max hold reaches past the report's end
    a = rep["trades"]["A_v1"][0]
    assert a["status"] == "filled" and a["entry_time"] >= T0 - timedelta(minutes=20) + timedelta(seconds=5)
    assert rep["engines"]["smart_money_v2"]["state"] == "unavailable (off in profile)"
    assert rep["matched"]["tokens_both"] == 1
    assert rep["verdict"].startswith("insufficient evidence")
