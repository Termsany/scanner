"""Entry Timing and Alpha Scoring V2 (Phase 8): unit, regression and adversarial tests of the pure modules.

Every test builds a point-in-time context by hand; no database, no network, no trading code.
"""

from __future__ import annotations

import copy
import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.intel.alpha import VERSIONS
from app.intel.alpha import config as C
from app.intel.alpha import evaluate as EV
from app.intel.alpha import execution as X
from app.intel.alpha import explain as E
from app.intel.alpha import features as F
from app.intel.alpha import gates as G
from app.intel.alpha import lifecycle as L
from app.intel.alpha import phase as P
from app.intel.alpha import regime as R
from app.intel.alpha import scores as S
from app.intel.alpha import timing as TM
from app.intel.alpha.features import Ctx

T = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
TOK = "Tok1111111111111111111111111111111111111111"
CFG = C.get("av2-prior-1")
BODY = CFG["body"]


def sec_feats(**kw):
    d = {"liquidity_usd": 53_000, "security_providers": "rugcheck", "is_honeypot": False, "is_mintable": False,
         "is_freezable": False, "buy_tax": 0, "sell_tax": 0, "top10_holders_pct": 20, "n_danger_risks": 0,
         "buys_h1": 100, "sells_h1": 60, "volume_m5": 2000, "volume_h1": 15000, "curve_status": "not_curve"}
    d.update(kw)
    return d


def ctx(**kw) -> Ctx:
    """A healthy, confirmed-accumulation candidate; override anything."""
    path = [(T - timedelta(minutes=60 - i), 1e-5 * (1 + 0.004 * i), "snapshot") for i in range(61)]
    base = dict(chain="solana", token=TOK, as_of=T, created_at=T - timedelta(hours=2),
                discovered_at=T - timedelta(minutes=30), price_path=path,
                liq_path=[(T - timedelta(minutes=30 - i), 50_000 + 100 * i) for i in range(31)],
                snapshot={"features": sec_feats(), "score_total": 70, "score_hard_fail": None},
                snapshot_at=T - timedelta(seconds=30), security_at=T - timedelta(minutes=5),
                sm={"v2_score": 72, "accumulation": {"qualified_buyers": 3, "independent_buyers": 3,
                                                     "net_flow_usd": 1500, "selling_pressure": 0.1,
                                                     "qualified_sellers": 0, "persistence_buckets": 3,
                                                     "qualified_buyer_wallets": ["W1", "W2", "OWN"]}},
                sm_at=T - timedelta(minutes=2), first_smart_entry_at=T - timedelta(minutes=20), sol_usd=150.0)
    base.update(kw)
    return Ctx(**base)


def run(c=None, cfg=CFG, **kw):
    return EV.evaluate(c or ctx(), cfg, **kw)


# ---- baseline -----------------------------------------------------------------------------------------------------
def test_healthy_candidate_is_a_shadow_entry_candidate_and_never_live():
    ev = run()
    assert ev["decision"] == "SHADOW_ENTRY_CANDIDATE"
    assert ev["live_execution"] is False and ev["gates"]["live_execution"] is False
    assert ev["phase"]["phase"] == "CONFIRMED_ACCUMULATION"
    assert ev["execution"]["estimated"] is True and ev["execution"]["confirmed"] is False
    for k in ("opportunity", "risk", "smart_money"):
        assert ev[k].get("calibrated") is False
    assert "not a probability" in ev["confidence"]["note"]


def test_same_inputs_same_outputs_and_config_hash_is_stable():
    a, b = run(), run()
    assert a == b
    assert C.get("av2-prior-1")["hash"] == CFG["hash"]
    body = copy.deepcopy(BODY)
    body["entry"]["enter_min"] = 61.0
    assert C.config_hash(body) != CFG["hash"]


def test_position_size_is_part_of_the_config_hash():
    assert C.get("av2-prior-1", position_sol=1.0)["hash"] != CFG["hash"]


def test_snapshot_round_trip_reproduces_the_evaluation():
    from app.intel.alpha.engine import restore_ctx, snapshot_ctx

    c = ctx(regime={"regime": "UNKNOWN", "confidence": 0.0, "version": "x"})
    snap = snapshot_ctx(c, {"source_agreement": 0.9})
    c2, counts = restore_ctx(snap)
    a = run(c, ctx_counts={"source_agreement": 0.9})
    b = run(c2, ctx_counts=counts)
    for k in ("decision", "reason_codes"):
        assert a[k] == b[k]
    for k in ("opportunity", "entry", "risk"):
        assert a[k]["score"] == b[k]["score"]
    assert a["confidence"]["value"] == b["confidence"]["value"]


# ---- configuration --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("path,value", [(("entry", "enter_min"), float("nan")),
                                        (("opportunity", "weights", "smart_money"), -1.0),
                                        (("entry", "watch_min"), 90.0),
                                        (("freshness", "half_life_s"), 0),
                                        (("extension", "z_full"), 0),
                                        (("execution", "position_sol"), 0)])
def test_invalid_configs_are_refused(path, value):
    body = copy.deepcopy(BODY)
    cur = body
    for k in path[:-1]:
        cur = cur[k]
    cur[path[-1]] = value
    with pytest.raises(C.ConfigError):
        C.validate(body)


def test_zero_weight_config_is_refused():
    body = copy.deepcopy(BODY)
    body["entry"]["weights"] = {k: 0.0 for k in body["entry"]["weights"]}
    with pytest.raises(C.ConfigError):
        C.validate(body)


def test_overrides_are_applied_in_order_and_recorded():
    eff, applied = C.effective(BODY, chain="ethereum", age_s=300, liquidity_usd=10_000, regime="RISK_ON")
    assert applied == ["chain:ethereum", "token_age:<15m", "liquidity:<20k"]
    assert eff["gates"]["min_liquidity_usd"] == 25_000.0
    assert eff["freshness"]["fresh_s"] == 180
    assert eff["execution"]["max_round_trip_pct"] == 12.0
    assert "overrides" not in eff


def test_priors_are_labelled_experimental():
    assert "experimental prior" in CFG["label"] and "not calibrated" in CFG["label"]


# ---- features: point in time, NaN, duplicates ------------------------------------------------------------------
def test_future_observations_are_never_read():
    future = [(T + timedelta(minutes=m), 1.0, "snapshot") for m in range(1, 30)]     # a 100000x spike later on
    c = ctx(price_path=ctx().price_path + future, liq_path=ctx().liq_path + [(T + timedelta(minutes=5), 1.0)])
    f = F.build(c)
    assert f["price_now_usd"] == pytest.approx(1e-5 * 1.24)
    assert f["dropped"]["price_points"] == 29 and f["dropped"]["liquidity_points"] == 1
    assert F.build(ctx())["vol_15m_pct"] == f["vol_15m_pct"]
    assert run(c)["decision"] == run()["decision"]


def test_future_context_timestamps_are_invalid_not_age_zero():
    f = F.build(ctx(discovered_at=T + timedelta(minutes=1)))
    assert f["since_discovery_s"] is None
    assert "discovered_at after as_of" in f["invalid"]
    ev = run(ctx(discovered_at=T + timedelta(minutes=1)))
    assert ev["decision"] == "INSUFFICIENT_DATA"
    assert any(r.startswith("DATA_INVALID") for r in ev["gates"]["reasons"])


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), "abc", True, Decimal("NaN")])
def test_num_rejects_non_finite_and_non_numbers(bad):
    assert F.num(bad) is None


def test_nan_and_infinity_inputs_never_reach_a_score():
    snap = {"features": sec_feats(liquidity_usd=float("nan"), buys_h1=float("inf"), volume_h1=0,
                                  top10_holders_pct=float("nan")), "score_total": float("nan"), "score_hard_fail": None}
    path = [(ts, float("nan") if i % 3 == 0 else p, s) for i, (ts, p, s) in enumerate(ctx().price_path)]
    sm = {"v2_score": float("inf"), "accumulation": {"qualified_buyers": float("nan"), "net_flow_usd": float("-inf"),
                                                     "selling_pressure": float("nan")}}
    ev = run(ctx(snapshot=snap, price_path=path, sm=sm, liq_path=[(T, float("inf"))]))

    def walk(o):
        if isinstance(o, float):
            assert math.isfinite(o)
        elif isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, (list, tuple)):
            for v in o:
                walk(v)
    walk({k: v for k, v in ev.items() if k != "as_of"})
    assert ev["features"]["sm_v2_score"] is None and "sm_v2_score" in ev["features"]["invalid"]


def test_duplicate_observations_are_counted_once():
    p = ctx().price_path
    f1 = F.build(ctx())
    f2 = F.build(ctx(price_path=p + p))
    assert f2["n_price_points_1h"] == f1["n_price_points_1h"]
    assert f2["vol_15m_pct"] == f1["vol_15m_pct"]
    assert f2["dropped"]["price_points"] == len(p)


def test_missing_data_is_none_with_a_reason_never_filled():
    f = F.build(Ctx(chain="solana", token=TOK, as_of=T))
    assert f["price_now_usd"] is None and "price_now_usd" in f["missing"]
    assert f["sm_v2_score"] is None and f["missing"]["sm_v2_score"]
    ev = run(Ctx(chain="solana", token=TOK, as_of=T))
    assert ev["decision"] == "INSUFFICIENT_DATA"
    assert ev["confidence"]["value"] <= BODY["confidence"]["cap_if_missing_critical"]


def test_realized_volatility_needs_points_and_ignores_points_after_until():
    pts = [(T - timedelta(minutes=i), 1.0 + (i % 2) * 0.01, "s") for i in range(10)]
    v, n = F.realized_vol_pct(pts, T - timedelta(hours=1), T)
    assert v is not None and v > 0 and n == 10
    v2, _ = F.realized_vol_pct(pts + [(T + timedelta(minutes=1), 100.0, "s")], T - timedelta(hours=1), T)
    assert v2 == v
    assert F.realized_vol_pct(pts[:3], T - timedelta(hours=1), T)[0] is None


# ---- market phases ---------------------------------------------------------------------------------------------------
def _ph(**f):
    base = {"resolution": "tick"}
    base.update(f)
    return P.classify(base, extension_score=f.pop("_ext", None) if "_ext" in f else None,
                      indicator_kinds=set(), too_late=80)


@pytest.mark.parametrize("feats,ext,kinds,phase", [
    ({"price_age_s": 4000, "trade_rate_per_s": 0}, None, set(), "INACTIVE"),
    ({"liq_change_15m_pct": -55.0}, None, set(), "LIQUIDITY_DETERIORATION"),
    ({"sm_selling_pressure": 0.8, "sm_qualified_sellers": 3, "sell_pressure": 1.0}, None, set(), "DISTRIBUTION"),
    ({"volume_accel_5m": 0.4, "buyer_growth_5m": -2, "drawdown_from_high_pct": -15}, 70, set(), "EXHAUSTION"),
    ({"ret_since_discovery_pct": 300, "vol_15m_pct": 5, "sell_pressure": 0.8}, 90, set(), "OVEREXTENDED"),
    ({"ret_5m_pct": 12, "vol_15m_pct": 6, "volume_accel_5m": 2.5, "buyer_growth_5m": 5,
      "drawdown_from_high_pct": -1}, 30, set(), "BREAKOUT"),
    ({"ret_15m_pct": 1, "vol_15m_pct": 5, "persistence_5m": 0.8, "imbalance_5m": 0.4,
      "drawdown_from_high_pct": -2}, 20, set(), "PRE_BREAKOUT"),
    ({"drawdown_from_high_pct": -20, "sell_pressure": 0.9, "liq_change_15m_pct": -2, "sm_selling_pressure": 0.1,
      "ret_1h_pct": 40}, 30, set(), "HEALTHY_PULLBACK"),
    ({"drawdown_from_high_pct": -20, "sell_pressure": 1.4, "persistence_5m": 0.7, "ret_5m_pct": 0.5,
      "sm_net_flow_usd": 100, "ret_1h_pct": 40}, 30, set(), "REACCUMULATION"),
    ({"sm_independent_buyers": 3, "sm_net_flow_usd": 500, "persistence_5m": 0.7}, 20, set(), "CONFIRMED_ACCUMULATION"),
    ({"imbalance_5m": 0.3, "buyer_growth_5m": 2, "age_s": 600}, 10, set(), "EARLY_ACCUMULATION"),
    ({}, None, set(), "UNKNOWN"),
])
def test_every_market_phase(feats, ext, kinds, phase):
    r = P.classify({"resolution": "tick", **feats}, extension_score=ext, indicator_kinds=kinds, too_late=80)
    assert r["phase"] == phase, r
    assert r["version"] == P.PHASE_VERSION
    assert 0.0 <= r["confidence"] <= 1.0
    if phase != "UNKNOWN":
        assert r["evidence"]


def test_price_alone_never_decides_a_trend_phase():
    r = P.classify({"ret_5m_pct": 30, "vol_15m_pct": 5, "drawdown_from_high_pct": 0, "resolution": "snapshot"},
                   extension_score=40, indicator_kinds=set(), too_late=80)
    assert r["phase"] == "UNKNOWN"


def test_missing_ticks_lower_phase_confidence():
    f = {"sm_independent_buyers": 3, "sm_net_flow_usd": 500, "persistence_5m": 0.7}
    a = P.classify({**f, "resolution": "tick"}, extension_score=20, indicator_kinds=set())
    b = P.classify({**f, "resolution": "snapshot"}, extension_score=20, indicator_kinds=set())
    c = P.classify({**f, "resolution": "none"}, extension_score=20, indicator_kinds=set())
    assert a["phase"] == b["phase"] == c["phase"]
    assert a["confidence"] > b["confidence"] > c["confidence"]


def test_phase_transition_is_flagged():
    r = P.classify({"liq_change_15m_pct": -60}, extension_score=None, indicator_kinds=set(),
                   previous="CONFIRMED_ACCUMULATION")
    assert r["changed"] is True and r["previous"] == "CONFIRMED_ACCUMULATION"


# ---- extension, freshness, detectors -----------------------------------------------------------------------------
def test_extension_is_volatility_and_age_relative_not_a_fixed_percentage():
    young = {"ret_since_discovery_pct": 60, "vol_15m_pct": 30, "age_s": 600, "since_discovery_s": 600}
    old = {"ret_since_discovery_pct": 60, "vol_15m_pct": 2, "age_s": 3 * 86400, "since_discovery_s": 600}
    a = TM.extension(young, BODY, chain="solana")["score"]
    b = TM.extension(old, BODY, chain="solana")["score"]
    assert a < 75 and b == 100.0          # the same +60 % is moderate for a 10-minute token, extreme for an old one


def test_extension_without_a_price_reference_is_unknown():
    assert TM.extension({}, BODY, chain="solana")["score"] is None


def test_too_late_entry_is_rejected_with_reasons():
    big = [(T - timedelta(minutes=60 - i), 1e-5 * (1 + 0.05 * i), "snapshot") for i in range(61)]
    ev = run(ctx(price_path=big))
    assert ev["extension"]["score"] >= 60
    assert ev["entry"]["class"] in ("TOO_LATE", "WAIT_FOR_PULLBACK", "REJECT")
    assert ev["decision"] in ("REJECTED_LATE_ENTRY", "WAIT_FOR_CONFIRMATION")


def _fresh(prior=None, **f):
    base = {"snapshot_age_s": 30, "price_now_usd": 1.0, "liquidity_usd": 50_000}
    base.update(f)
    return TM.freshness(base, BODY, as_of=T, prior=prior, phase="CONFIRMED_ACCUMULATION", risk=20,
                        exec_status="FEASIBLE")


def test_freshness_states():
    assert _fresh()["state"] == "FRESH"
    assert _fresh(snapshot_age_s=600)["state"] == "WEAKENING"
    assert _fresh(snapshot_age_s=4000)["state"] == "STALE"
    assert _fresh(snapshot_age_s=None)["state"] == "STALE"
    p = {"status": "CANDIDATE", "created_at": T - timedelta(minutes=2), "price_usd": 1.0, "liquidity_usd": 50_000,
         "phase": "CONFIRMED_ACCUMULATION", "risk": 20, "exec_status": "FEASIBLE",
         "expires_at": T + timedelta(minutes=20)}
    assert _fresh(p)["state"] == "FRESH"
    assert _fresh(p, price_now_usd=1.5)["state"] == "INVALIDATED"
    assert _fresh(p, liquidity_usd=20_000)["state"] == "INVALIDATED"
    assert _fresh({**p, "expires_at": T - timedelta(seconds=1)})["state"] == "STALE"


def test_signal_decay_is_monotonic():
    scores = [_fresh({"status": "WAITING", "created_at": T - timedelta(seconds=s), "price_usd": 1.0,
                      "expires_at": T + timedelta(hours=1)})["score"] for s in (0, 100, 200, 290)]
    assert scores == sorted(scores, reverse=True)


def test_expired_signal_needs_fresh_evidence_to_restart():
    ended = {"status": "EXPIRED", "terminal_at": T - timedelta(seconds=60), "episode": 1}
    assert _fresh(ended, snapshot_age_s=120)["state"] == "STALE"          # evidence older than the end
    assert _fresh(ended, snapshot_age_s=10)["state"] == "FRESH"           # newer evidence


def test_a_signal_from_after_as_of_is_ignored():
    future = {"status": "CANDIDATE", "created_at": T + timedelta(minutes=5), "price_usd": 0.1}
    assert _fresh(future)["state"] == "FRESH"
    assert "drift_pct" not in _fresh(future)


def test_breakout_and_pullback_detectors_need_more_than_price():
    f = {"volume_accel_5m": 2.0, "buyer_growth_5m": 3, "sm_net_flow_usd": 100, "liq_change_15m_pct": 5,
         "organic_share": 0.8, "resolution": "tick"}
    d = {x["kind"]: x for x in TM.detectors(f, phase="BREAKOUT", prior_phase="PRE_BREAKOUT", ext=30,
                                             indicator_kinds=set())}
    assert d["accumulation_breakout"]["detected"] and d["liquidity_supported_breakout"]["detected"]
    bare = {x["kind"]: x for x in TM.detectors({"resolution": "tick"}, phase="BREAKOUT",
                                                prior_phase="PRE_BREAKOUT", ext=30, indicator_kinds=set())}
    assert not bare["accumulation_breakout"]["detected"]
    assert bare["accumulation_breakout"]["reason"] == "price-only evidence"
    snap = {x["kind"]: x for x in TM.detectors({**f, "resolution": "snapshot"}, phase="BREAKOUT",
                                                prior_phase="PRE_BREAKOUT", ext=30, indicator_kinds=set())}
    assert snap["accumulation_breakout"]["confidence"] < d["accumulation_breakout"]["confidence"]
    failed = {x["kind"]: x for x in TM.detectors({"drawdown_from_high_pct": -12, "volume_accel_5m": 0.5,
                                                  "imbalance_5m": -0.3, "resolution": "tick"},
                                                 phase="UNKNOWN", prior_phase="BREAKOUT", ext=None,
                                                 indicator_kinds=set())}
    assert failed["failed_breakout"]["detected"]
    assert not failed["momentum_exhaustion"]["detected"]


@pytest.mark.parametrize("score,cov,phase,ext,fresh,ex,cls", [
    (None, 1.0, "BREAKOUT", 10, "FRESH", "FEASIBLE", "INSUFFICIENT_DATA"),
    (80, 0.3, "BREAKOUT", 10, "FRESH", "FEASIBLE", "INSUFFICIENT_DATA"),
    (80, 1.0, "UNKNOWN", 10, "FRESH", "FEASIBLE", "INSUFFICIENT_DATA"),
    (80, 1.0, "UNKNOWN", 90, "FRESH", "FEASIBLE", "TOO_LATE"),
    (80, 1.0, "UNKNOWN", 65, "FRESH", "FEASIBLE", "WAIT_FOR_PULLBACK"),
    (80, 1.0, "DISTRIBUTION", 10, "FRESH", "FEASIBLE", "REJECT"),
    (80, 1.0, "BREAKOUT", 10, "INVALIDATED", "FEASIBLE", "REJECT"),
    (80, 1.0, "BREAKOUT", 10, "FRESH", "INFEASIBLE", "REJECT"),
    (80, 1.0, "INACTIVE", 10, "FRESH", "FEASIBLE", "REJECT"),
    (80, 1.0, "BREAKOUT", 85, "FRESH", "FEASIBLE", "TOO_LATE"),
    (80, 1.0, "EXHAUSTION", 10, "FRESH", "FEASIBLE", "TOO_LATE"),
    (80, 1.0, "OVEREXTENDED", 50, "FRESH", "FEASIBLE", "WAIT_FOR_PULLBACK"),
    (80, 1.0, "BREAKOUT", 65, "FRESH", "FEASIBLE", "WAIT_FOR_PULLBACK"),
    (80, 1.0, "BREAKOUT", 10, "STALE", "FEASIBLE", "WATCH"),
    (65, 1.0, "EARLY_ACCUMULATION", 10, "FRESH", "FEASIBLE", "WAIT_FOR_CONFIRMATION"),
    (60, 1.0, "CONFIRMED_ACCUMULATION", 10, "FRESH", "FEASIBLE", "ENTER_CANDIDATE"),
    (59.9, 1.0, "CONFIRMED_ACCUMULATION", 10, "FRESH", "FEASIBLE", "WATCH"),
    (40, 1.0, "EARLY_ACCUMULATION", 10, "FRESH", "FEASIBLE", "WAIT_FOR_CONFIRMATION"),
    (39.9, 1.0, "CONFIRMED_ACCUMULATION", 10, "FRESH", "FEASIBLE", "REJECT"),
])
def test_entry_classes_and_score_boundaries(score, cov, phase, ext, fresh, ex, cls):
    assert TM.classify(score, cov, phase, ext, fresh, ex, BODY["entry"])[0] == cls


def test_entry_score_is_capped_by_data_confidence():
    ev = run()
    f = ev["features"]
    lo = TM.entry_score(f, BODY, phase=ev["phase"], ext=ev["extension"], fresh=ev["freshness"],
                        execution=ev["execution"], data_confidence=0.0)
    assert lo["score"] <= 40.0
    assert lo["raw"] == ev["entry"]["raw"]


# ---- execution feasibility -------------------------------------------------------------------------------------------
def _ex(f=None, **kw):
    base = {"liquidity_usd": 50_000, "vol_15m_pct": 5.0}
    base.update(f or {})
    args = dict(chain="solana", curve=None, quote=None, security={"known": True, "buy_tax": 0, "sell_tax": 0},
                sol_usd=150.0, as_of_ts=T.timestamp())
    args.update(kw)
    return X.feasibility(base, BODY, **args)


def test_execution_bases_and_break_even():
    a = _ex()
    assert a["basis"] == "reported_liquidity" and a["status"] == "FEASIBLE"
    assert a["break_even_move_pct"] > a["round_trip_cost_pct"] > 0
    assert a["confidence"] < 0.9 and a["estimated"] and not a["confirmed"]
    q = _ex(quote={"at": T.timestamp() - 5, "price_impact_pct": 0.4})
    assert q["basis"] == "quote" and q["confidence"] > a["confidence"]
    old = _ex(quote={"at": T.timestamp() - 300, "price_impact_pct": 0.4})
    assert old["basis"] == "reported_liquidity" and any("ignored" in r for r in old["reasons"])
    fut = _ex(quote={"at": T.timestamp() + 60, "price_impact_pct": 0.4})
    assert fut["basis"] != "quote"
    curve = _ex({"liquidity_usd": None, "curve_status": "bonding"}, curve={"real_sol_lamports": 20 * 10**9})
    assert curve["basis"] == "curve_reserves" and curve["venue"] == "solana_curve"
    assert curve["price_impact_pct"] == pytest.approx(0.5 / 50 * 100)


def test_execution_infeasible_cases():
    assert _ex({"liquidity_usd": 4_000})["status"] == "INFEASIBLE"        # below min_liquidity_usd
    big = _ex({"liquidity_usd": 8_000}, sol_usd=1500.0)                    # $750 into a $4,000 side: 18.75 %
    assert big["status"] == "INFEASIBLE" and any("price impact" in r for r in big["reasons"])
    assert _ex({"liquidity_usd": 6_000})["status"] in ("FEASIBLE", "MARGINAL")
    assert _ex(security={"known": True, "is_honeypot": True, "buy_tax": 0, "sell_tax": 0})["status"] == "INFEASIBLE"
    assert _ex(security={"known": True, "buy_tax": 0, "sell_tax": 60})["status"] == "INFEASIBLE"
    assert _ex({"liquidity_usd": None})["status"] == "UNKNOWN"


def test_chart_price_is_never_an_executable_price():
    a = _ex()
    assert "price_usd" not in a and a["basis"] != "chart"


def test_unknown_evm_taxes_stay_unknown_never_zero():
    r = _ex(chain="ethereum", security={"known": True}, sol_usd=None)
    assert r["tax_pct_round_trip"] is None and "token taxes" in r["missing"]
    assert r["status"] == "UNKNOWN"


def test_curve_status_matches_the_v1_feature_values():
    # app.intel.features.curve_status returns "bonding" / "graduated" / "not_curve"
    r = _ex({"curve_status": "bonding"}, quote={"at": T.timestamp(), "price_impact_pct": 0.2})
    assert r["venue"] == "solana_curve"


# ---- scores, risk, confidence ------------------------------------------------------------------------------------------
def test_correlated_participation_evidence_is_not_double_counted():
    f = {"sm_v2_score": 80, "sm_independent_buyers": 4, "sm_persistence_buckets": 5, "buyer_growth_5m": 10}
    o = S.opportunity(f, BODY, fresh={"score": None}, indicator_kinds=set())
    grp = o["groups"]["participation"]
    assert grp["combined"] <= max(grp["members"].values())
    assert o["score"] <= max(v for v in o["components"].values() if v is not None)
    tie = S.opportunity({"sm_v2_score": 80, "sm_independent_buyers": 4, "sm_persistence_buckets": 4,
                         "independent_net_groups_5m": 3, "buyer_growth_5m": 6}, BODY, fresh={"score": None},
                        indicator_kinds=set())
    g = tie["groups"]["participation"]
    assert g["combined"] <= 100 and g["combined"] <= max(g["members"].values())


def test_artificial_volume_is_not_rewarded():
    f = {"organic_share": 0.9, "imbalance_5m": 0.8, "volume_accel_5m": 3.0, "persistence_5m": 0.9}
    clean = S.opportunity(f, BODY, fresh={"score": None}, indicator_kinds=set())
    wash = S.opportunity(f, BODY, fresh={"score": None}, indicator_kinds={"wash_trading"})
    assert wash["components"]["organic_demand"] <= 30
    assert wash["components"]["momentum_quality"] < clean["components"]["momentum_quality"]


def test_unknown_security_is_never_treated_as_safe():
    snap = {"features": sec_feats(security_providers=None), "score_total": 70, "score_hard_fail": None}
    ev = run(ctx(snapshot=snap))
    assert ev["risk"]["security_known"] is False
    assert "security" in ev["confidence"]["missing_critical"]
    assert ev["decision"] != "SHADOW_ENTRY_CANDIDATE"
    assert "SEC_UNKNOWN" in ev["reason_codes"]
    assert ev["risk"]["dimensions"]["honeypot"] is None


@pytest.mark.parametrize("override,code", [({"is_honeypot": True}, "SEC_HONEYPOT"),
                                           ({"cannot_sell_all": True}, "SEC_CANNOT_SELL_ALL"),
                                           ({"owner_can_change_balance": True}, "SEC_OWNER_CAN_CHANGE_BALANCE")])
def test_confirmed_security_failures_cannot_be_overridden(override, code):
    snap = {"features": sec_feats(**override), "score_total": 99, "score_hard_fail": None}
    sm = {"v2_score": 100, "accumulation": {"qualified_buyers": 20, "independent_buyers": 20, "net_flow_usd": 1e6,
                                            "persistence_buckets": 10, "selling_pressure": 0}}
    ev = run(ctx(snapshot=snap, sm=sm))
    assert ev["decision"] == "REJECTED_SECURITY"
    assert code in ev["gates"]["reasons"]
    assert ev["risk"]["score"] == 100.0
    assert set(ev["ablations"].values()) == {"REJECTED_SECURITY"}     # security is never ablated


def test_v1_hard_fail_is_a_security_failure():
    snap = {"features": sec_feats(), "score_total": 0, "score_hard_fail": "honeypot"}
    assert run(ctx(snapshot=snap))["decision"] == "REJECTED_SECURITY"


def test_risk_dimensions_and_unknown_floor():
    sec = S.security_view({"features": sec_feats(is_freezable=True)}, "solana")
    r = S.risk({"liquidity_usd": 50_000}, BODY, sec=sec, early=None, indicators=[], ex={"status": "FEASIBLE"})
    assert r["dimensions"]["authorities_and_flags"] == 70.0
    unk = S.risk({}, BODY, sec={"known": False}, early=None, indicators=[], ex={})
    assert unk["score"] >= BODY["risk"]["unknown_floor_share"] * unk["data_uncertainty"] * 100 - 1e-9
    assert unk["data_uncertainty"] > 0.5


def test_data_confidence_is_capped_when_critical_evidence_is_missing():
    ev = run(ctx(liq_path=[], snapshot={"features": sec_feats(liquidity_usd=None), "score_total": 70,
                                        "score_hard_fail": None}))
    assert ev["confidence"]["value"] <= BODY["confidence"]["cap_if_missing_critical"]
    assert any("missing critical" in x for x in ev["confidence"]["low_reasons"])
    assert ev["decision"] == "INSUFFICIENT_DATA"


def test_score_directions_are_consistent():
    """Higher opportunity / entry / confidence = better; higher risk / extension = worse."""
    good = run()
    worse_liq = run(ctx(liq_path=[(T - timedelta(minutes=15), 100_000), (T, 40_000)]))
    assert worse_liq["risk"]["score"] > good["risk"]["score"]
    assert worse_liq["entry"]["components"]["liquidity_support"] < 50


# ---- gates ------------------------------------------------------------------------------------------------------------
def _gates(**kw):
    ev = run()
    args = dict(cfg=BODY, f=ev["features"], opp=ev["opportunity"], risk=ev["risk"], conf=ev["confidence"],
                ex=ev["execution"], entry=ev["entry"], indicators=[])
    args.update(kw)
    return G.evaluate(**args)


def test_every_gate_and_its_order():
    ev = run()
    assert _gates()["decision"] == "SHADOW_ENTRY_CANDIDATE"
    assert _gates(risk={**ev["risk"], "hard_failures": ["honeypot"]})["decision"] == "REJECTED_SECURITY"
    assert _gates(conf={**ev["confidence"], "missing_critical": ["price"]})["decision"] == "INSUFFICIENT_DATA"
    inds = [{"kind": "bundled_launch", "status": "observed", "severity": "high"}]
    assert _gates(indicators=inds)["decision"] == "REJECTED_MANIPULATION"
    assert _gates(risk={**ev["risk"], "score": 90.0})["decision"] == "REJECTED_MANIPULATION"
    assert _gates(f={**ev["features"], "liquidity_usd": 1000})["decision"] == "REJECTED_LIQUIDITY"
    assert _gates(f={**ev["features"], "liq_change_15m_pct": -50})["decision"] == "REJECTED_LIQUIDITY"
    assert _gates(ex={**ev["execution"], "status": "INFEASIBLE", "reasons": ["x"]})["decision"] == "REJECTED_EXECUTION"
    assert _gates(entry={**ev["entry"], "class": "TOO_LATE"})["decision"] == "REJECTED_LATE_ENTRY"
    assert _gates(entry={**ev["entry"], "class": "WAIT_FOR_PULLBACK"})["decision"] == "WAIT_FOR_CONFIRMATION"
    assert _gates(opp={**ev["opportunity"], "score": None})["decision"] == "INSUFFICIENT_DATA"
    assert _gates(opp={**ev["opportunity"], "score": 20.0})["decision"] == "REJECTED_LOW_OPPORTUNITY"
    assert _gates(opp={**ev["opportunity"], "score": 50.0})["decision"] == "WATCH"
    assert _gates(conf={**ev["confidence"], "value": 0.1})["decision"] == "INSUFFICIENT_DATA"
    assert _gates(conf={**ev["confidence"], "value": 0.4})["decision"] == "WATCH"
    assert _gates(risk={**ev["risk"], "security_known": False})["decision"] == "WATCH"
    # first failing gate decides, every failure is recorded
    both = _gates(risk={**ev["risk"], "hard_failures": ["honeypot"]}, f={**ev["features"], "liquidity_usd": 1})
    assert both["decision"] == "REJECTED_SECURITY"
    assert any(r.startswith("LIQ_") for r in both["reasons"])
    assert [g["gate"] for g in both["gates"]] == ["security", "data", "manipulation", "liquidity", "execution",
                                                  "entry_timing", "opportunity", "confidence", "classification"]
    assert all(g["live_execution"] is False for g in (_gates(),))


def test_ablations_run_on_the_same_inputs():
    ev = run()
    kw = dict(cfg=BODY, f=ev["features"], opp=ev["opportunity"], risk={**ev["risk"], "score": 90.0},
              conf=ev["confidence"], ex=ev["execution"], entry=ev["entry"], indicators=[])
    a = G.ablations(**kw)
    assert set(a) == set(G.ABLATIONS)
    assert a["no_manipulation"] == "SHADOW_ENTRY_CANDIDATE"
    assert G.evaluate(**kw)["decision"] == "REJECTED_MANIPULATION"


# ---- explanation ------------------------------------------------------------------------------------------------------
def test_explanation_is_deterministic_and_excludes_own_wallets():
    a = run(own_wallets={"OWN"})
    b = run(own_wallets={"OWN"})
    assert a["explanation"] == b["explanation"] and a["reason_codes"] == b["reason_codes"]
    xp = a["explanation"]
    assert "OWN" not in xp["smart_wallets"] and xp["smart_wallets"] == ["W1", "W2"]
    for k in ("discovered_because", "attractive_because", "independent_entities", "market_phase", "freshness",
              "execution", "risk_indicators", "missing_data", "decision", "decision_reasons", "summary"):
        assert k in xp
    assert xp["execution"]["estimated"] is True and xp["execution"]["confirmed"] is False
    assert all(c == c.upper() for c in a["reason_codes"])


def test_reason_codes_cover_rejections():
    snap = {"features": sec_feats(is_honeypot=True), "score_total": 99, "score_hard_fail": None}
    codes = run(ctx(snapshot=snap))["reason_codes"]
    assert "DECISION_REJECTED_SECURITY" in codes and "SEC_HARD_HONEYPOT" in codes


# ---- regime -----------------------------------------------------------------------------------------------------------
def test_regime_needs_two_inputs_and_is_point_in_time():
    assert R.classify(chain="solana", as_of=T, v1_bucket=None, native=None, launches_last_h=None,
                      launches_avg_h=None, died_share_24h=None)["regime"] == "UNKNOWN"
    series = [(T - timedelta(minutes=10 * i), 150 * (1 + 0.01 * (10 - i))) for i in range(10)]
    future = series + [(T + timedelta(hours=1), 1.0)]
    assert R.native_stats(future, T) == R.native_stats(series, T)
    nat = R.native_stats(series, T)
    r = R.classify(chain="solana", as_of=T, v1_bucket={"regime": "risk_on"}, native=nat, launches_last_h=30,
                   launches_avg_h=10, died_share_24h=None)
    assert r["regime"] in R.REGIMES and r["regime"] != "UNKNOWN" and 0 < r["confidence"] <= 1
    lowliq = R.classify(chain="solana", as_of=T, v1_bucket={"regime": "risk_off"}, native=None, launches_last_h=None,
                        launches_avg_h=None, died_share_24h=None, median_liquidity_usd=5_000)
    assert lowliq["regime"] == "LOW_LIQUIDITY"


def test_regime_does_not_change_any_threshold_in_the_prior():
    a = run(ctx(regime={"regime": "RISK_OFF"}))
    b = run(ctx(regime={"regime": "RISK_ON"}))
    assert a["decision"] == b["decision"] and a["config_overrides"] == b["config_overrides"]


# ---- lifecycle --------------------------------------------------------------------------------------------------------
FRESH = {"state": "FRESH", "reasons": []}


def test_lifecycle_create_confirm_wait_expire_invalidate():
    c = L.step(None, decision="SHADOW_ENTRY_CANDIDATE", fresh=FRESH, as_of=T, ttl_s=1800)
    assert c["action"] == "create" and c["status"] == "CANDIDATE" and c["episode"] == 1
    assert [b for _, b, _ in c["transitions"]] == ["DETECTED", "CANDIDATE"]
    assert c["expires_at"] == T + timedelta(seconds=1800)
    d = L.step(None, decision="WATCH", fresh=FRESH, as_of=T, ttl_s=1800)
    assert d["status"] == "DETECTED"
    up = L.step({"status": "DETECTED", "episode": 1}, decision="SHADOW_ENTRY_CANDIDATE", fresh=FRESH, as_of=T,
                ttl_s=1800)
    assert [b for _, b, _ in up["transitions"]] == ["CONFIRMED", "CANDIDATE"]
    w = L.step({"status": "CANDIDATE", "episode": 1}, decision="WATCH", fresh=FRESH, as_of=T, ttl_s=1800)
    assert w["status"] == "WAITING"
    ex = L.step({"status": "WAITING", "episode": 1}, decision="WATCH", fresh={"state": "STALE", "expired": True,
                                                                            "reasons": ["signal expired"]},
                as_of=T, ttl_s=1800)
    assert ex["status"] == "EXPIRED" and ex["terminal"]
    for dec, why in L.INVALIDATING.items():
        r = L.step({"status": "CANDIDATE", "episode": 1}, decision=dec, fresh=FRESH, as_of=T, ttl_s=1800)
        assert r["status"] == "INVALIDATED" and why in r["transitions"][0][2]
    inv = L.step({"status": "CANDIDATE", "episode": 1}, decision="WATCH",
                 fresh={"state": "INVALIDATED", "reasons": ["liquidity -50% since the signal"]}, as_of=T, ttl_s=1800)
    assert inv["status"] == "INVALIDATED"


def test_terminal_episode_is_never_reopened_without_fresh_evidence():
    ended = {"status": "INVALIDATED", "episode": 2}
    assert L.step(ended, decision="SHADOW_ENTRY_CANDIDATE", fresh={"state": "STALE"}, as_of=T,
                  ttl_s=1800)["action"] == "none"
    new = L.step(ended, decision="SHADOW_ENTRY_CANDIDATE", fresh=FRESH, as_of=T, ttl_s=1800)
    assert new["action"] == "create" and new["episode"] == 3


def test_rejections_without_an_episode_create_nothing():
    for dec in ("REJECTED_SECURITY", "INSUFFICIENT_DATA", "REJECTED_LOW_OPPORTUNITY"):
        assert L.step(None, decision=dec, fresh=FRESH, as_of=T, ttl_s=1800)["action"] == "none"


# ---- comparison and calibration -------------------------------------------------------------------------------------
def _rows(n=40):
    from app.intel.alpha.compare import compare  # noqa: F401

    out = []
    for i in range(n):
        cand = i % 4 == 0
        out.append({"chain": "solana", "token": f"T{i % 25}", "time": T + timedelta(minutes=i), "weight": 1.0 if cand
                    else 4.0, "decision": "SHADOW_ENTRY_CANDIDATE" if cand else "WATCH",
                    "ablations": {"no_manipulation": "SHADOW_ENTRY_CANDIDATE" if i % 2 == 0 else "WATCH"},
                    "v1_score": 60 + i % 30, "v1_hard_fail": None, "security_known": True,
                    "smart_money_score": 50 + i % 40, "early_score": 70, "entry_class": "ENTER_CANDIDATE",
                    "entry_score": 50 + i % 50, "opportunity_score": 40 + i % 60, "round_trip_cost_pct": 3.0,
                    "outcomes": {"24h": {"status": "COMPLETE", "net_return_pct": 10.0 if cand else -5.0,
                                         "first_hit": {"t50_s20": "target" if cand else "stop"}}}})
    return out


def test_comparison_uses_one_population_matched_coverage_and_holds_out_the_test_split():
    from app.intel.alpha.compare import compare

    r = compare(_rows(), horizon="24h")
    assert r["population"]["rows"] == 32 and r["population"]["held_out_rows"] == 8
    v = r["variants"]
    assert set(v) >= {"v1", "v1_quality", "smart_money_only", "early_only", "entry_timing_only",
                      "v2_no_manipulation", "v2_complete"}
    k = v["v2_complete"]["n_selected"]
    assert v["v1"]["matched_coverage_top_k"]["k"] == k
    assert v["v1"]["matched_coverage_top_k"]["n_selected"] == k
    assert v["v2_complete"]["descriptive_only"] is True            # 8 outcomes < 30
    assert r["calibrated"] is False and "Holm" in r["multiple_testing"]
    assert 0 < v["v2_complete"]["coverage"] < 1


def test_sample_size_and_readiness_flags():
    from app.intel.alpha.compare import compare, sample_size_two_proportions

    assert 300 <= sample_size_two_proportions() <= 400
    rd = compare(_rows(), horizon="24h")["readiness"]
    assert rd["descriptive_ready"] is False and rd["calibration_ready"] is False


def test_calibration_waits_for_enough_outcomes():
    from app.intel.alpha.compare import calibration

    c = calibration(_rows(), "24h", "t50_s20")
    assert c["ready"] is False and c["brier"] is None and c["calibrated"] is False
    assert c["reliability"]


def test_versions_are_recorded():
    ev = run()
    assert ev["versions"] == VERSIONS and ev["config_hash"] == CFG["hash"]
    assert all(v for v in VERSIONS.values())


def test_explain_top_handles_empty_components():
    assert E._top({}) == []
