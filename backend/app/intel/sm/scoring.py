"""Wallet Quality Score V2 (experimental, versioned): interpretable dimensions, small-sample shrinkage, recency.

Every dimension is in [0, 1] (0.5 = no evidence either way) or None (no data). The score is a weighted mean of the
available dimensions, then shrunk toward 0.5 by the statistical confidence n / (n + K). It is a ranking aid,
NOT a probability of profit: nothing here is calibrated. The weights are a starting point chosen by hand
(documented in WALLET_SCORING.md) and must only be tuned on train / validation splits, never on the test split.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Sequence

from app.intel.sm import WALLET_SCORE_VERSION
from app.intel.sm.metrics import MIN_TRADES

WEIGHTS = {                          # experimental; sum = 1
    "profitability": 0.22, "consistency": 0.14, "early_discovery": 0.08, "exit_quality": 0.06,
    "risk_management": 0.12, "copyability": 0.14, "independence": 0.08, "recent_performance": 0.16,
}
K_CONFIDENCE = 20          # pseudo-trades: confidence = n / (n + K)
K_RETURN = 10              # shrink the mean return toward 0 with this many pseudo-trades at 0 %
K_RATE = 6                 # shrink rates toward 0.5
RETURN_SCALE = 25.0        # a shrunk mean return of +25 % maps to ~0.73
WINSOR = 200.0             # winsorize returns at +-200 % before averaging (one moon-shot cannot carry a wallet)
HALF_LIFE_DAYS = 14.0      # recency weighting
INACTIVE_DAYS = 30         # after this long without a closed trade the recent dimension decays to neutral


def logistic(x: float, scale: float) -> float:
    return 1.0 / (1.0 + math.exp(-x / scale))


def shrink_mean(xs: Sequence[float], k: float = K_RETURN, prior: float = 0.0,
                weights: Sequence[float] | None = None) -> float | None:
    if not xs:
        return None
    w = list(weights) if weights is not None else [1.0] * len(xs)
    sw = sum(w)
    if sw <= 0:
        return None
    clipped = [max(-WINSOR, min(WINSOR, x)) for x in xs]
    mean = sum(x * wi for x, wi in zip(clipped, w)) / sw
    return (sw * mean + k * prior) / (sw + k)


def shrink_rate(k: float, n: float, prior: float = 0.5, strength: float = K_RATE) -> float | None:
    if n <= 0:
        return None
    return (k + prior * strength) / (n + strength)


def decay_weight(age_days: float, half_life: float = HALF_LIFE_DAYS) -> float:
    return 0.5 ** (max(age_days, 0.0) / half_life)


@dataclass
class WalletScore:
    score: float | None
    raw_score: float | None
    confidence: float
    dimensions: dict[str, float | None]
    explain: dict[str, str] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    insufficient: bool = False
    version: str = WALLET_SCORE_VERSION

    def as_dict(self) -> dict[str, Any]:
        return {"score": self.score, "raw_score": self.raw_score, "confidence": self.confidence,
                "dimensions": self.dimensions, "explain": self.explain, "missing": self.missing,
                "insufficient": self.insufficient, "version": self.version, "weights": WEIGHTS,
                "calibrated": False}


def score_wallet(m: dict[str, Any], returns: Sequence[tuple[datetime, float]], as_of: datetime, *,
                 copyability: float | None = None, cluster_size: int | None = None) -> WalletScore:
    n = int(m.get("closed_trades") or 0)
    conf = round(n / (n + K_CONFIDENCE), 4)
    dims: dict[str, float | None] = {}
    why: dict[str, str] = {}
    rets = [r for _, r in returns]

    s = shrink_mean(rets)
    dims["profitability"] = None if s is None else logistic(s, RETURN_SCALE)
    why["profitability"] = f"mean return {s:+.1f}% after shrinkage over {n} trades" if s is not None else "no trades"

    pw = m.get("positive_week_share")
    top = m.get("largest_trade_share")
    if pw is None and top is None:
        dims["consistency"] = None
    else:
        weeks = int(m.get("weeks_active") or 0)
        base = shrink_rate((pw or 0.5) * weeks, weeks) if pw is not None else 0.5
        penalty = max(0.0, (top or 0.0) - 0.5)          # more than half the profit from one trade
        dims["consistency"] = max(0.0, (base or 0.5) - penalty)
        why["consistency"] = f"positive weeks {pw}, best trade share {top}"

    early = m.get("early_entries") or 0
    acc = m.get("early_entry_accuracy")
    dims["early_discovery"] = shrink_rate(acc * early, early) if acc is not None else None
    eff = m.get("exit_efficiency")
    dims["exit_quality"] = eff
    ml = m.get("median_loss_pct")
    hhi = m.get("risk_concentration_hhi")
    if ml is None and hhi is None:
        dims["risk_management"] = None
    else:
        loss_part = 1.0 - min(1.0, abs(ml or 0.0) / 100.0)
        conc_part = 1.0 - (hhi if hhi is not None else 0.5)
        dims["risk_management"] = 0.5 * loss_part + 0.5 * conc_part
        why["risk_management"] = f"median loss {ml}%, concentration HHI {hhi}"
    dims["copyability"] = copyability
    dims["independence"] = None if cluster_size is None else 1.0 / max(1, cluster_size)

    # recency-weighted mean return; decays to neutral when the wallet stops trading
    if returns:
        ages = [(as_of - t).total_seconds() / 86400 for t, _ in returns]
        w = [decay_weight(a) for a in ages]
        rr = shrink_mean(rets, weights=w)
        idle = min(ages)
        fade = decay_weight(max(0.0, idle - INACTIVE_DAYS), HALF_LIFE_DAYS)
        dims["recent_performance"] = None if rr is None else 0.5 + (logistic(rr, RETURN_SCALE) - 0.5) * fade
        why["recent_performance"] = f"half-life {HALF_LIFE_DAYS:g} d, last trade {idle:.1f} d ago"
    else:
        dims["recent_performance"] = None

    avail = {k: v for k, v in dims.items() if v is not None}
    missing = sorted(k for k, v in dims.items() if v is None)
    if n < MIN_TRADES or not avail:
        return WalletScore(None, None, conf, {k: _r(v) for k, v in dims.items()}, why, missing, True)
    wsum = sum(WEIGHTS[k] for k in avail)
    raw = sum(WEIGHTS[k] * v for k, v in avail.items()) / wsum
    shrunk = conf * raw + (1 - conf) * 0.5
    return WalletScore(round(shrunk * 100, 2), round(raw * 100, 2), conf, {k: _r(v) for k, v in dims.items()},
                       why, missing, False)


def _r(v: float | None) -> float | None:
    return None if v is None else round(v, 4)
