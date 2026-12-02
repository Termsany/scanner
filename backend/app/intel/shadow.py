"""Shadow scores: experimental, versioned, computed from the same point-in-time features and stored as
`intel_signal_events` with mode='shadow' and strategy ids 'shadow:<name>'.

They never create a `signals` row, never publish to the live channel and are never read by the live trader or the
paper engine (tests/test_intel_isolation.py). They exist to be compared with V1 on identical candidates.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class ShadowScorer:
    strategy_id: str
    version: str
    threshold: float
    fn: Callable[[dict[str, Any], dict[str, Any]], float | None]
    description: str


def _strict_security(f: dict[str, Any], s: dict[str, Any]) -> float | None:
    """V1's total, but only when the security data is complete and shows no danger risk (else no score)."""
    if s.get("score_total") is None or f.get("security_providers") is None:
        return None
    if f.get("n_danger_risks") or f.get("is_mintable") is None or f.get("is_freezable") is None:
        return None
    return float(s["score_total"])


def _momentum_liquidity(f: dict[str, Any], s: dict[str, Any]) -> float | None:
    """0-100 from flow and depth only: vol/liq 1h, buy/sell ratio, 1h change (capped) and log liquidity."""
    vl, bs, ch, liq = f.get("vol_liq_h1"), f.get("buy_sell_ratio_h1"), f.get("price_change_h1"), f.get("liquidity_usd")
    if None in (vl, bs, ch, liq) or liq <= 0:
        return None
    a = 30.0 * min(max(vl, 0.0), 2.0) / 2.0
    b = 25.0 * min(max(bs - 1.0, 0.0), 1.0)
    c = 20.0 * (min(max(ch, 0.0), 100.0) / 100.0) if ch <= 300 else 0.0
    d = 25.0 * min(max(math.log10(liq) - 4.0, 0.0), 2.0) / 2.0
    return round(a + b + c + d, 2)


SHADOW_SCORERS: tuple[ShadowScorer, ...] = (
    ShadowScorer("shadow:v1_strict_security", "0.1.0", 75.0, _strict_security,
                 "V1 total, only with complete security data and no danger risk"),
    ShadowScorer("shadow:momentum_liquidity", "0.1.0", 70.0, _momentum_liquidity,
                 "Flow and depth only (no security, no smart money): a deliberately naive comparison"),
)
