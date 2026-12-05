"""Point-in-time deployer reputation (version dr-1.0.0).

Leakage rule: for a token launched at t, a deployer's history only includes launches created before t whose outcome
was already known before t (EdLaunch.outcome_known_at <= t). Outcomes are labelled by the engine at the time Sirb
learns them (graduation event, or 24 h without graduation -> died / rugged), and that time is what is stored.

Separate outputs:
  reputation   0-100, graduation and survival rate shrunk toward the base rate (small samples stay near the prior)
  risk         0-100, shrunk rate of rugged launches, developer sells soon after launch and launch spam
  confidence   0-1, n_known / (n_known + K): a new deployer has confidence 0 and reputation None, and is NOT
               penalised for having no history (risk stays at the prior, flagged "no history")
Recency weighting: each launch weighs 0.5 ** (age_days / HALF_LIFE_DAYS).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Sequence

from app.intel.early import DEPLOYER_VERSION

K = 5.0                       # prior strength (pseudo-launches)
HALF_LIFE_DAYS = 30.0
PRIOR_GOOD = 0.05             # experimental prior: share of pump.fun launches that graduate is small
PRIOR_BAD = 0.30
SPAM_WINDOW = timedelta(hours=24)
SPAM_N = 3


@dataclass
class Launch:
    token: str
    created_at: datetime
    outcome: str | None = None              # graduated | died | rugged | open
    outcome_known_at: datetime | None = None
    dev_sold_at: datetime | None = None
    liquidity_removed_at: datetime | None = None
    funder: str | None = None
    security_flags: int = 0                 # danger risks reported by the security providers at the time


def reputation(launches: Sequence[Launch], as_of: datetime, *, exclude_token: str | None = None) -> dict[str, Any]:
    prior = [x for x in launches if x.created_at < as_of and x.token != exclude_token]
    known = [x for x in prior if x.outcome in ("graduated", "died", "rugged") and x.outcome_known_at is not None
             and x.outcome_known_at <= as_of]
    recent = [x for x in prior if as_of - x.created_at <= SPAM_WINDOW]
    ev: dict[str, Any] = {"launches_before": len(prior), "known_outcomes": len(known),
                          "launches_24h": len(recent), "funders": sorted({x.funder for x in prior if x.funder})[:5],
                          "coverage": round(len(known) / len(prior), 4) if prior else None}
    if not known:
        risk = PRIOR_BAD * 100 + (15.0 if len(recent) >= SPAM_N else 0.0)
        return {"version": DEPLOYER_VERSION, "reputation": None, "risk": round(min(risk, 100.0), 2),
                "confidence": 0.0, "reasons": ["no_history"] + (["launch_spam"] if len(recent) >= SPAM_N else []),
                "evidence": ev}
    wsum = good = bad = devsell = sec = 0.0
    for x in known:
        w = 0.5 ** (max((as_of - x.created_at).total_seconds(), 0) / 86400 / HALF_LIFE_DAYS)
        wsum += w
        good += w * (x.outcome == "graduated")
        bad += w * (x.outcome == "rugged")
        devsell += w * (x.dev_sold_at is not None and x.dev_sold_at <= as_of
                        and x.dev_sold_at - x.created_at <= timedelta(hours=1))
        sec += w * (x.security_flags > 0)
    g = (good + K * PRIOR_GOOD) / (wsum + K)
    b = (bad + K * PRIOR_BAD) / (wsum + K)
    ds = (devsell + K * PRIOR_BAD) / (wsum + K)
    rep = round(100 * min(1.0, g / (PRIOR_GOOD * 4)), 2)       # 100 = a shrunk graduation rate of 20%+
    risk = 100 * (0.5 * b + 0.3 * ds + 0.2 * ((sec + K * 0.1) / (wsum + K)))
    reasons = []
    if b > PRIOR_BAD * 1.5:
        reasons.append("rug_history")
    if ds > PRIOR_BAD * 1.5:
        reasons.append("fast_dev_selling")
    if len(recent) >= SPAM_N:
        risk += 15.0
        reasons.append("launch_spam")
    if g > PRIOR_GOOD * 2:
        reasons.append("graduation_history")
    ev.update({"weighted_n": round(wsum, 3), "graduated_rate_shrunk": round(g, 4), "rugged_rate_shrunk": round(b, 4),
               "fast_dev_sell_rate_shrunk": round(ds, 4),
               "outcomes": {o: sum(1 for x in known if x.outcome == o) for o in ("graduated", "died", "rugged")}})
    return {"version": DEPLOYER_VERSION, "reputation": rep, "risk": round(min(risk, 100.0), 2),
            "confidence": round(len(known) / (len(known) + K), 4), "reasons": reasons, "evidence": ev}


def label_outcome(x: Launch, now: datetime, *, after: timedelta = timedelta(hours=24)) -> tuple[str, datetime] | None:
    """The outcome Sirb can state now for an open launch (None while it is too early to say)."""
    if x.outcome not in (None, "open"):
        return None
    if now - x.created_at < after:
        return None
    if x.liquidity_removed_at is not None or (x.dev_sold_at is not None
                                              and x.dev_sold_at - x.created_at <= timedelta(hours=1)):
        return "rugged", now
    return "died", now
