"""Versioned scoring configurations (Phase 8, §16). EXPERIMENTAL PRIORS: every number below is a starting
assumption chosen before any Alpha V2 outcome was measured. None was fitted to data, and none may be tuned on the
final test split (app.intel.stats.guard_test_split). A configuration is identified by its content hash; every
evaluation stores the hash and the effective timestamp, so any decision can be reproduced exactly.

Overrides are applied in a fixed order: chain, token age bucket, liquidity bucket, market regime. The prior has
no regime overrides on purpose: regimes are used for research segmentation before they may change a threshold.
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

LABEL = "experimental prior (not fitted, not calibrated)"

_BASE: dict[str, Any] = {
    "opportunity": {
        # weights over the opportunity components; renormalised over the components that are known
        "weights": {"early_discovery": 0.15, "smart_money": 0.20, "accumulation": 0.15, "organic_demand": 0.15,
                    "liquidity_growth": 0.10, "momentum_quality": 0.10, "buyer_growth": 0.05, "deployer": 0.05,
                    "freshness": 0.05},
        # correlated evidence: inside a group the strongest member counts fully, the others only 25 %
        "groups": {"participation": ["smart_money", "accumulation", "buyer_growth"],
                   "flow": ["organic_demand", "momentum_quality"]},
        "group_others_share": 0.25,
    },
    "entry": {
        "weights": {"freshness": 0.15, "phase": 0.20, "persistence": 0.10, "extension": 0.20,
                    "liquidity_support": 0.10, "execution": 0.15, "distribution": 0.10},
        "phase_value": {"EARLY_ACCUMULATION": 70, "CONFIRMED_ACCUMULATION": 85, "PRE_BREAKOUT": 80, "BREAKOUT": 60,
                        "HEALTHY_PULLBACK": 75, "REACCUMULATION": 80, "OVEREXTENDED": 15, "EXHAUSTION": 10,
                        "DISTRIBUTION": 0, "LIQUIDITY_DETERIORATION": 0, "INACTIVE": 5, "UNKNOWN": None},
        "enter_min": 60.0, "watch_min": 40.0, "too_late_extension": 80.0, "pullback_extension": 60.0,
        "min_coverage": 0.5,
    },
    "extension": {
        # extension is measured in volatility units, not a fixed percentage; age / liquidity / chain scale it
        "z_full": 4.0,                  # a move of 4 expected-volatility units since the reference = 100
        "min_vol_pct": {"<15m": 25.0, "15m-1h": 15.0, "1h-6h": 8.0, "6h-24h": 5.0, ">24h": 3.0},
    },
    "freshness": {"fresh_s": 300, "weakening_s": 900, "stale_s": 1800, "half_life_s": 600,
                  "max_drift_pct": 30.0, "evidence_max_age_s": 1800, "invalidate_liq_drop_pct": -40.0,
                  "invalidate_risk_rise": 20.0,
                  # a signal episode expires this long after it was created unless invalidated first
                  "signal_ttl_s": 1800},
    "execution": {
        "position_sol": 0.5, "position_usd": 100.0,
        "fees_pct": {"solana_curve": 1.0, "solana_amm": 0.3, "evm_amm": 0.3},          # assumptions, per side
        "network_fee": {"solana_sol": 0.000005, "solana_priority_sol": 0.0005,
                        "ethereum_usd": 5.0, "base_usd": 0.05, "bsc_usd": 0.10},     # assumptions, per swap
        "entry_delay_s": {"solana": 2.0, "ethereum": 12.0, "base": 2.0, "bsc": 3.0},
        "quote_max_age_s": 30, "max_impact_pct": 5.0, "max_round_trip_pct": 15.0, "marginal_round_trip_pct": 8.0,
        "min_liquidity_usd": 5_000.0, "curve_virtual_sol": 30.0,
    },
    "risk": {"max_risk": 60.0, "unknown_floor_share": 0.5, "max_sell_tax_pct": 10.0, "max_buy_tax_pct": 10.0,
             "top10_high_pct": 50.0},
    "confidence": {"min": 0.5, "critical": ["price", "liquidity", "security"], "cap_if_missing_critical": 0.35,
                   "max_age_s": {"market": 300, "security": 3600, "smart_money": 1800, "early": 300, "ticks": 120}},
    "gates": {"opportunity_min": 60.0, "opportunity_watch_min": 40.0, "min_liquidity_usd": 5_000.0,
              "liquidity_drop_pct": -40.0},
    "overrides": {
        "chain": {"ethereum": {"execution": {"min_liquidity_usd": 25_000.0}, "gates": {"min_liquidity_usd": 25_000.0}}},
        "token_age": {"<15m": {"freshness": {"fresh_s": 180, "weakening_s": 480, "stale_s": 900}}},
        "liquidity": {"<20k": {"execution": {"max_round_trip_pct": 12.0}}},
        "regime": {},
    },
}

# av2-prior-2 (Phase 9): av2-prior-1 plus read-only quote evidence. A quote fetched during a live pass is stamped
# after the pass's as_of (as_of is floored to the interval for idempotency); it may be used up to quote_max_lead_s
# later, and only its impact / route / fees, never its price. The lead is recorded with the decision.
_PRIOR2 = copy.deepcopy(_BASE)
_PRIOR2["execution"].update({"quote_max_lead_s": 120, "require_exit_route": True})

PRIORS: dict[str, dict[str, Any]] = {
    "av2-prior-1": {"id": "av2-prior-1", "version": "1.0.0", "label": LABEL,
                    "effective_from": "2026-12-02T00:00:00+00:00", "body": _BASE},
    "av2-prior-2": {"id": "av2-prior-2", "version": "2.0.0", "label": LABEL,
                    "effective_from": "2026-12-03T00:00:00+00:00", "body": _PRIOR2},
}


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def config_hash(body: dict[str, Any]) -> str:
    return hashlib.sha256(canonical(body).encode()).hexdigest()[:16]


class ConfigError(ValueError):
    pass


def _numbers(obj: Any, path: str = "") -> list[tuple[str, Any]]:
    if isinstance(obj, dict):
        return [x for k, v in obj.items() for x in _numbers(v, f"{path}.{k}" if path else str(k))]
    if isinstance(obj, (list, tuple)):
        return [x for i, v in enumerate(obj) for x in _numbers(v, f"{path}[{i}]")]
    return [(path, obj)] if isinstance(obj, (int, float)) and not isinstance(obj, bool) else []


def validate(body: dict[str, Any]) -> None:
    """Refuse a configuration that could produce NaN, a division by zero or an inverted threshold."""
    import math

    for path, v in _numbers(body):
        if not math.isfinite(float(v)):
            raise ConfigError(f"{path} is not finite")
    for dim in ("opportunity", "entry"):
        w = body[dim]["weights"]
        if any(float(x) < 0 for x in w.values()) or sum(float(x) for x in w.values()) <= 0:
            raise ConfigError(f"{dim}.weights must be non-negative and sum above 0")
    for g, members in body["opportunity"]["groups"].items():
        if any(m not in body["opportunity"]["weights"] for m in members):
            raise ConfigError(f"opportunity group {g} names an unknown component")
    if not 0 <= float(body["opportunity"]["group_others_share"]) <= 1:
        raise ConfigError("group_others_share must be within 0..1")
    e = body["entry"]
    if not (0 <= float(e["watch_min"]) <= float(e["enter_min"]) <= 100):
        raise ConfigError("entry thresholds must satisfy 0 <= watch_min <= enter_min <= 100")
    if not (0 <= float(e["pullback_extension"]) <= float(e["too_late_extension"]) <= 100):
        raise ConfigError("pullback_extension must not exceed too_late_extension")
    g = body["gates"]
    if not (0 <= float(g["opportunity_watch_min"]) <= float(g["opportunity_min"]) <= 100):
        raise ConfigError("gate thresholds must satisfy opportunity_watch_min <= opportunity_min")
    fr = body["freshness"]
    if not (0 < float(fr["fresh_s"]) <= float(fr["stale_s"])) or float(fr["half_life_s"]) <= 0 \
            or float(fr["signal_ttl_s"]) <= 0:
        raise ConfigError("freshness windows must be positive and fresh_s <= stale_s")
    if float(body["extension"]["z_full"]) <= 0 or any(float(v) <= 0 for v in body["extension"]["min_vol_pct"].values()):
        raise ConfigError("extension scales must be positive")
    x = body["execution"]
    if float(x["position_sol"]) <= 0 or float(x["position_usd"]) <= 0 or float(x["curve_virtual_sol"]) <= 0:
        raise ConfigError("execution sizes must be positive")
    if not 0 <= float(body["confidence"]["min"]) <= 1:
        raise ConfigError("confidence.min must be within 0..1")


def get(config_id: str, *, position_sol: float | None = None, position_usd: float | None = None) -> dict[str, Any]:
    """A configuration by id, validated, with its content hash. Research position sizes from the settings are part
    of the body (so they are part of the hash): two runs with different sizes are two configurations."""
    if config_id not in PRIORS:
        raise KeyError(f"unknown Alpha V2 config {config_id!r}")
    c = copy.deepcopy(PRIORS[config_id])
    if position_sol is not None:
        c["body"]["execution"]["position_sol"] = float(position_sol)
    if position_usd is not None:
        c["body"]["execution"]["position_usd"] = float(position_usd)
    validate(c["body"])
    c["hash"] = config_hash(c["body"])
    return c


def _merge(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(a)
    for k, v in b.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
    return out


def age_bucket(age_s: float | None) -> str | None:
    if age_s is None:
        return None
    m = age_s / 60
    return "<15m" if m < 15 else "15m-1h" if m < 60 else "1h-6h" if m < 360 else "6h-24h" if m < 1440 else ">24h"


def liquidity_bucket(liq: float | None) -> str | None:
    if liq is None:
        return None
    return "<20k" if liq < 20_000 else "20k-100k" if liq < 100_000 else "100k-1m" if liq < 1_000_000 else ">1m"


def effective(body: dict[str, Any], *, chain: str, age_s: float | None, liquidity_usd: float | None,
              regime: str | None) -> tuple[dict[str, Any], list[str]]:
    """The settings that apply to one candidate, and which overrides were applied (recorded with the decision)."""
    ov = body.get("overrides") or {}
    eff = {k: v for k, v in body.items() if k != "overrides"}
    applied = []
    for kind, key in (("chain", chain), ("token_age", age_bucket(age_s)),
                      ("liquidity", liquidity_bucket(liquidity_usd)), ("regime", regime)):
        o = (ov.get(kind) or {}).get(key) if key else None
        if o:
            eff = _merge(eff, o)
            applied.append(f"{kind}:{key}")
    if applied:
        validate(eff)
    return eff, applied
