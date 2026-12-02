"""Token lifecycle (version tl-1.0.0): a state assigned from evidence available at `as_of` only.

States: CREATED, FIRST_LIQUIDITY, FIRST_TRADES, EARLY_ACCUMULATION, GROWING_ACTIVITY, GRADUATING, GRADUATED,
EXPANSION, DISTRIBUTION, LIQUIDITY_DETERIORATION, INACTIVE, UNKNOWN.

This is a description of what the data shows now, not a prediction: tokens skip states, go back, or stay UNKNOWN.
Rules are checked in priority order (first match wins) and every result carries the rule's evidence. Confidence:
high = trade stream and curve / pool state both present; medium = one of them; low = only provider snapshots.
A transition is stored only when the state changes (append-only intel_ed_lifecycle_events).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from app.intel.early import LIFECYCLE_VERSION
from app.intel.features import key

STATES = ("CREATED", "FIRST_LIQUIDITY", "FIRST_TRADES", "EARLY_ACCUMULATION", "GROWING_ACTIVITY", "GRADUATING",
          "GRADUATED", "EXPANSION", "DISTRIBUTION", "LIQUIDITY_DETERIORATION", "INACTIVE", "UNKNOWN")

INACTIVE_AFTER = timedelta(minutes=30)
EARLY_WINDOW = timedelta(minutes=15)
GRADUATED_RECENT = timedelta(minutes=30)


@dataclass
class LcInput:
    as_of: datetime
    created_at: datetime | None = None
    liquidity_at: datetime | None = None
    first_trade_at: datetime | None = None
    last_activity_at: datetime | None = None
    graduated_at: datetime | None = None
    progress: float | None = None
    n_trades: int = 0
    liquidity_removed: dict[str, Any] | None = None      # a non-migration LIQUIDITY_REMOVED event's data
    momentum: dict[str, Any] = field(default_factory=dict)  # momentum()["windows"]
    has_trades_stream: bool = False
    has_state_stream: bool = False


def _w(m: dict[str, Any], w: str, feat: str, k: str) -> Any:
    f = (m.get(w) or {}).get(feat) or {}
    return f.get(k) if f.get("available", True) else None


def classify(x: LcInput) -> tuple[str, dict[str, Any], str]:
    conf = "high" if x.has_trades_stream and x.has_state_stream else \
        "medium" if (x.has_trades_stream or x.has_state_stream) else "low"
    m = x.momentum or {}
    if x.created_at is None and x.first_trade_at is None and x.liquidity_at is None:
        return "UNKNOWN", {"rule": "no creation, liquidity or trade observed"}, "low"
    if x.liquidity_removed:
        return "LIQUIDITY_DETERIORATION", {"rule": "liquidity removal observed / inferred",
                                           "event": x.liquidity_removed}, conf
    if x.last_activity_at is not None and x.as_of - x.last_activity_at > INACTIVE_AFTER:
        return "INACTIVE", {"rule": f"no activity for > {INACTIVE_AFTER}", "last": x.last_activity_at.isoformat()}, conf
    stb5 = _w(m, "300", "sell_pressure", "sell_to_buy")
    b5, s5 = _w(m, "300", "buyers", "unique_buyers"), _w(m, "300", "buyers", "unique_sellers")
    distributing = stb5 is not None and stb5 > 1.2 and b5 is not None and s5 is not None and s5 > b5
    if x.graduated_at is not None:
        if distributing:
            return "DISTRIBUTION", {"rule": "sells > 1.2x buys and more sellers than buyers (5 min)",
                                    "sell_to_buy": stb5, "buyers": b5, "sellers": s5}, conf
        if x.as_of - x.graduated_at <= GRADUATED_RECENT:
            return "GRADUATED", {"rule": "graduated within 30 min", "at": x.graduated_at.isoformat()}, conf
        r15 = _w(m, "900", "price", "return_pct")
        if r15 is not None and r15 > 0:
            return "EXPANSION", {"rule": "after graduation, 15 min return > 0", "return_pct": r15}, conf
        return "GRADUATED", {"rule": "graduated; no expansion evidence", "at": x.graduated_at.isoformat()}, conf
    if distributing:
        return "DISTRIBUTION", {"rule": "sells > 1.2x buys and more sellers than buyers (5 min)",
                                "sell_to_buy": stb5}, conf
    if x.progress is not None and x.progress >= 80:
        return "GRADUATING", {"rule": "bonding-curve progress >= 80%", "progress": x.progress}, conf
    rate1, rate15 = _w(m, "60", "trade_rate", "per_s"), _w(m, "900", "trade_rate", "per_s")
    grow = _w(m, "60", "buyers", "buyer_growth")
    if rate1 is not None and rate15 and rate1 > 1.5 * rate15 and (grow or 0) > 0:
        return "GROWING_ACTIVITY", {"rule": "1 min trade rate > 1.5x 15 min rate and buyer growth > 0",
                                    "rate_1m": rate1, "rate_15m": rate15, "buyer_growth": grow}, conf
    nf5 = _w(m, "300", "net_flow", "net_lamports")
    imb5 = _w(m, "300", "imbalance", "buy_sell")
    born = x.created_at or x.first_trade_at
    if born is not None and x.as_of - born <= EARLY_WINDOW and ((nf5 or 0) > 0 or (imb5 or 0) > 0.2):
        return "EARLY_ACCUMULATION", {"rule": "first 15 min, net inflow or buy imbalance > 0.2",
                                      "net_flow_lamports": nf5, "imbalance": imb5}, conf
    if x.first_trade_at is not None:
        return "FIRST_TRADES", {"rule": "trades observed, no stronger pattern", "n_trades": x.n_trades}, conf
    if x.liquidity_at is not None:
        return "FIRST_LIQUIDITY", {"rule": "liquidity present, no trade observed yet"}, conf
    return "CREATED", {"rule": "token created, nothing else observed"}, conf


def transition(chain: str, token: str, prev: str | None, x: LcInput, evidence_until: datetime
               ) -> dict[str, Any] | None:
    state, ev, conf = classify(x)
    if state == prev:
        return None
    return {"event_key": key(LIFECYCLE_VERSION, chain, token, state, x.as_of.isoformat()), "chain": chain,
            "token_address": token, "from_state": prev, "to_state": state, "effective_at": x.as_of,
            "evidence_until": evidence_until, "confidence": conf, "evidence": ev, "version": LIFECYCLE_VERSION}
