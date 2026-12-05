"""Explainable market phase classification (Phase 8, §5). Experimental (mp-1.0.0-exp).

Each phase is a rule over point-in-time features. A rule needs evidence beyond price: price alone never decides a
phase other than INACTIVE / UNKNOWN. Rules are checked in a fixed order (deterioration and distribution first,
because they matter most for an entry), and the first rule whose required inputs are present and whose
conditions hold wins. The result records the phase, a confidence, the supporting observations, the inputs that
were missing, and the detector version. Not every token follows a cycle: when no rule matches with enough
evidence the answer is UNKNOWN, not a guess.

Confidence = (share of the rule's inputs that were known) x (resolution: 1.0 with tick data, 0.7 with
DexScreener snapshots only) x (how clearly the conditions held, 0.5-1.0).
"""

from __future__ import annotations

from typing import Any, Callable

from app.intel.alpha import PHASE_VERSION

PHASES = ("EARLY_ACCUMULATION", "CONFIRMED_ACCUMULATION", "PRE_BREAKOUT", "BREAKOUT", "HEALTHY_PULLBACK",
          "REACCUMULATION", "OVEREXTENDED", "EXHAUSTION", "DISTRIBUTION", "LIQUIDITY_DETERIORATION", "INACTIVE",
          "UNKNOWN")


def _clip(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


Rule = tuple[str, tuple[str, ...], Callable[[dict[str, Any], dict[str, Any]], tuple[bool, float, list[str]]]]


def _inactive(f, x):
    age = f.get("price_age_s")
    rate = f.get("trade_rate_per_s")
    ok = age is not None and age > 1800 and (rate is None or rate == 0)
    # without a trade stream a silent chart may be a data gap, not inactivity: lower strength
    return ok, 1.0 if rate == 0 else 0.5, [f"last chart price {age:.0f}s ago" if age is not None else "",
                                            "no trades in 5 min" if rate == 0 else "no trade stream (data gap?)"]


def _liq_det(f, x):
    ch15 = f.get("liq_change_15m_pct")
    kinds = x.get("indicator_kinds", set())
    hit = (ch15 is not None and ch15 <= -30) or bool(kinds & {"liquidity_deterioration", "rapid_liquidity_removal"})
    ev = []
    if ch15 is not None:
        ev.append(f"liquidity {ch15:+.1f}% in 15 min")
    ev += [f"indicator {k}" for k in sorted(kinds & {"liquidity_deterioration", "rapid_liquidity_removal"})]
    strength = 1.0 if (ch15 is not None and ch15 <= -50) else 0.75
    return hit, strength, ev


def _distribution(f, x):
    smp, sms = f.get("sm_selling_pressure"), f.get("sm_qualified_sellers") or 0
    sp, ng = f.get("sell_pressure"), f.get("independent_net_groups_5m")
    dd = f.get("drawdown_from_high_pct")
    a = smp is not None and smp >= 0.6 and sms >= 2
    b = sp is not None and sp >= 1.5 and (ng is not None and ng < 0) and (dd is not None and dd <= -5)
    kinds = x.get("indicator_kinds", set())
    c = "coordinated_distribution" in kinds
    ev = []
    if a:
        ev.append(f"qualified wallets selling: pressure {smp:.2f}, {sms} sellers")
    if b:
        ev.append(f"sell/buy {sp:.2f}, net independent groups {ng}, {dd:+.1f}% from 1h high")
    if c:
        ev.append("coordinated distribution indicator")
    return a or b or c, 1.0 if (a and (b or c)) else 0.75, ev


def _exhaustion(f, x):
    ext = x.get("extension_score")
    va, bg, dd = f.get("volume_accel_5m"), f.get("buyer_growth_5m"), f.get("drawdown_from_high_pct")
    ok = ext is not None and ext >= 60 and va is not None and va < 0.7 and (bg is None or bg <= 0) \
        and dd is not None and dd <= -10
    return ok, 0.8, [f"extension {ext}", f"volume acceleration {va}", f"buyer growth {bg}", f"{dd}% from high"]


def _overextended(f, x):
    ext = x.get("extension_score")
    ok = ext is not None and ext >= x.get("too_late", 80)
    return ok, _clip(0.5 + (ext or 0) / 200), [f"extension score {ext} (volatility-adjusted)"]


def _breakout(f, x):
    r5, vol, va = f.get("ret_5m_pct"), f.get("vol_15m_pct"), f.get("volume_accel_5m")
    bg, hi_dd = f.get("buyer_growth_5m"), f.get("drawdown_from_high_pct")
    support = (va is not None and va >= 1.5) and ((bg is not None and bg > 0) or
                                                  (f.get("imbalance_5m") or 0) > 0.2)
    move = r5 is not None and vol is not None and r5 >= max(2.0, 1.0 * vol)
    near_high = hi_dd is not None and hi_dd >= -2
    return move and support and near_high, 0.85, [f"+{r5}% in 5 min vs volatility {vol}%",
                                                  f"volume acceleration {va}", f"buyer growth {bg}"]


def _pre_breakout(f, x):
    r15, vol = f.get("ret_15m_pct"), f.get("vol_15m_pct")
    pers, imb, dd = f.get("persistence_5m"), f.get("imbalance_5m"), f.get("drawdown_from_high_pct")
    tight = r15 is not None and vol is not None and abs(r15) <= max(3.0, 0.75 * vol)
    flow = (pers is not None and pers >= 0.6) and (imb is not None and imb > 0.2)
    ok = tight and flow and dd is not None and dd >= -5
    return ok, 0.75, [f"15 min range {r15}% within volatility {vol}%", f"positive flow persistence {pers}",
                      f"imbalance {imb}"]


def _healthy_pullback(f, x):
    dd, sp, l15 = f.get("drawdown_from_high_pct"), f.get("sell_pressure"), f.get("liq_change_15m_pct")
    smp = f.get("sm_selling_pressure")
    ok = dd is not None and -35 <= dd <= -10 and sp is not None and sp < 1.2 and \
        (l15 is None or l15 >= -10) and (smp is None or smp < 0.5) and (x.get("prior_up_move") is True)
    return ok, 0.75, [f"{dd}% from the 1h high after an up-move", f"sell/buy {sp}",
                      f"liquidity 15 min {l15}", f"qualified selling pressure {smp}"]


def _reaccumulation(f, x):
    dd, pers, r5 = f.get("drawdown_from_high_pct"), f.get("persistence_5m"), f.get("ret_5m_pct")
    nf, ng = f.get("sm_net_flow_usd"), f.get("independent_net_groups_5m")
    flow = (pers is not None and pers >= 0.6) or (nf is not None and nf > 0) or (ng is not None and ng > 0)
    ok = dd is not None and -35 <= dd <= -5 and flow and r5 is not None and r5 >= -2 and x.get("prior_up_move")
    return ok, 0.7, [f"{dd}% from the high, stabilising (5 min {r5}%)", f"persistence {pers}",
                     f"qualified net flow {nf}", f"net independent groups {ng}"]


def _confirmed(f, x):
    ind, nf, pers = f.get("sm_independent_buyers"), f.get("sm_net_flow_usd"), f.get("persistence_5m")
    smb = f.get("sm_persistence_buckets")
    ext = x.get("extension_score")
    ok = ind is not None and ind >= 2 and nf is not None and nf > 0 and \
        ((pers is not None and pers >= 0.6) or (smb is not None and smb >= 2)) and (ext is None or ext < 60)
    return ok, 0.85, [f"{ind} independent qualified buyers", f"qualified net flow ${nf}",
                      f"persistence {pers} / buckets {smb}"]


def _early(f, x):
    imb, bg, age = f.get("imbalance_5m"), f.get("buyer_growth_5m"), f.get("age_s")
    ng = f.get("independent_net_groups_5m")
    ext = x.get("extension_score")
    ok = ((imb is not None and imb > 0) and ((bg is not None and bg > 0) or (ng is not None and ng > 0))) and \
        (age is None or age < 3 * 3600) and (ext is None or ext < 50)
    return ok, 0.65, [f"buy/sell imbalance {imb}", f"buyer growth {bg}", f"net independent groups {ng}"]


RULES: list[Rule] = [
    ("INACTIVE", ("price_age_s",), _inactive),
    ("LIQUIDITY_DETERIORATION", ("liq_change_15m_pct",), _liq_det),
    ("DISTRIBUTION", ("sm_selling_pressure", "sell_pressure", "independent_net_groups_5m",
                      "drawdown_from_high_pct"), _distribution),
    ("EXHAUSTION", ("volume_accel_5m", "buyer_growth_5m", "drawdown_from_high_pct"), _exhaustion),
    ("OVEREXTENDED", ("ret_since_discovery_pct", "vol_15m_pct"), _overextended),
    ("BREAKOUT", ("ret_5m_pct", "vol_15m_pct", "volume_accel_5m", "buyer_growth_5m", "drawdown_from_high_pct"),
     _breakout),
    ("PRE_BREAKOUT", ("ret_15m_pct", "vol_15m_pct", "persistence_5m", "imbalance_5m"), _pre_breakout),
    ("HEALTHY_PULLBACK", ("drawdown_from_high_pct", "sell_pressure", "liq_change_15m_pct"), _healthy_pullback),
    ("REACCUMULATION", ("drawdown_from_high_pct", "persistence_5m", "ret_5m_pct", "sm_net_flow_usd"),
     _reaccumulation),
    ("CONFIRMED_ACCUMULATION", ("sm_independent_buyers", "sm_net_flow_usd", "persistence_5m"), _confirmed),
    ("EARLY_ACCUMULATION", ("imbalance_5m", "buyer_growth_5m", "independent_net_groups_5m"), _early),
]
# Inputs that are price-only: a rule supported only by these is not enough evidence.
PRICE_ONLY = {"price_age_s", "ret_5m_pct", "ret_15m_pct", "ret_since_discovery_pct", "vol_15m_pct",
              "drawdown_from_high_pct"}


def classify(f: dict[str, Any], *, extension_score: float | None, indicator_kinds: set[str],
             too_late: float = 80.0, previous: str | None = None) -> dict[str, Any]:
    res_factor = {"tick": 1.0, "snapshot": 0.7}.get(f.get("resolution"), 0.5)
    r1h = f.get("ret_1h_pct")
    x = {"extension_score": extension_score, "indicator_kinds": indicator_kinds, "too_late": too_late,
         "prior_up_move": (r1h is not None and r1h > 10) or ((f.get("ret_since_discovery_pct") or 0) > 15)}
    tried = []
    for name, inputs, fn in RULES:
        known = [i for i in inputs if f.get(i) is not None]
        if not known:
            tried.append({"phase": name, "skipped": "no inputs"})
            continue
        try:
            ok, strength, ev = fn(f, x)
        except Exception as e:          # a broken rule must not break classification
            tried.append({"phase": name, "error": type(e).__name__})
            continue
        if not ok:
            continue
        non_price = [i for i in known if i not in PRICE_ONLY]
        if name not in ("INACTIVE", "OVEREXTENDED") and not non_price and not indicator_kinds:
            tried.append({"phase": name, "rejected": "price-only evidence"})
            continue
        if name == "OVEREXTENDED" and not (f.get("sell_pressure") is not None or f.get("volume_accel_5m") is not None
                                           or f.get("sm_net_flow_usd") is not None):
            tried.append({"phase": name, "rejected": "price-only evidence"})
            continue
        conf = round(_clip(len(known) / len(inputs)) * res_factor * _clip(strength, 0.5, 1.0), 3)
        return {"phase": name, "confidence": conf, "evidence": [e for e in ev if e],
                "missing": sorted(set(inputs) - set(known)), "previous": previous,
                "changed": previous is not None and previous != name, "version": PHASE_VERSION}
    return {"phase": "UNKNOWN", "confidence": 0.0, "evidence": [], "previous": previous,
            "changed": previous is not None and previous != "UNKNOWN",
            "missing": sorted({i for _, ins, _ in RULES for i in ins if f.get(i) is None}),
            "tried": tried[:12], "version": PHASE_VERSION}
