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
    },
    "extension": {
        # extension is measured in volatility units, not a fixed percentage; age / liquidity / chain scale it
        "z_full": 4.0,                  # a move of 4 expected-volatility units since the reference = 100
        "min_vol_pct": {"<15m": 25.0, "15m-1h": 15.0, "1h-6h": 8.0, "6h-24h": 5.0, ">24h": 3.0},
    },
    "freshness": {"fresh_s": 300, "weakening_s": 900, "stale_s": 1800, "half_life_s": 600,
                  "max_drift_pct": 30.0, "evidence_max_age_s": 1800},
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

PRIORS: dict[str, dict[str, Any]] = {
    "av2-prior-1": {"id": "av2-prior-1", "version": "1.0.0", "label": LABEL,
                    "effective_from": "2026-12-02T00:00:00+00:00", "body": _BASE},
}


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def config_hash(body: dict[str, Any]) -> str:
    return hashlib.sha256(canonical(body).encode()).hexdigest()[:16]


def get(config_id: str) -> dict[str, Any]:
    if config_id not in PRIORS:
        raise KeyError(f"unknown Alpha V2 config {config_id!r}")
    c = copy.deepcopy(PRIORS[config_id])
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
    return eff, applied
