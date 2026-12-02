"""Token-level smart money accumulation and the shadow Smart Money Score V2.

Inputs are point-in-time: the token's wallet movements detected by t, each wallet's registry state, latest score
and copyability as of t, and the clustering as of t. One cluster counts as one independent participant. Buys and
sells are tracked separately (accumulation vs distribution). Size enters through a capped log, so one large
purchase cannot dominate.

Smart Money Score V2 (experimental, 0-100, NOT a probability): weighted components, each recorded with evidence.
It runs in shadow only; Alpha Scoring V1 and its W1 smart-wallet component are unchanged.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Sequence

from app.intel.sm import SM_SCORE_VERSION
from app.intel.sm.reconstruct import Movement
from app.intel.sm.registry import S

SIZE_CAP_USD = 5_000.0       # a buy above this counts as this
WEIGHTS = {"wallet_quality": 0.22, "independent_participation": 0.2, "net_accumulation": 0.14,
           "persistence": 0.1, "copyability": 0.1, "entry_freshness": 0.1, "distribution_risk": 0.08,
           "data_confidence": 0.06}
FRESH_HALF_LIFE_MIN = 30.0
PERSIST_BUCKET_MIN = 10


@dataclass
class WalletView:
    state: str | None
    score: float | None = None          # 0-100 wallet quality (V2)
    confidence: float | None = None
    copyability: float | None = None


def _size_w(usd: float | None) -> float:
    if not usd or usd <= 0:
        return 0.5                       # unknown size: half weight
    return math.log1p(min(usd, SIZE_CAP_USD)) / math.log1p(SIZE_CAP_USD)


def accumulation(token: str, moves: Sequence[Movement], t: datetime, wallets: dict[str, WalletView],
                 clustering: Any | None, *, launch_at: datetime | None = None) -> dict[str, Any]:
    ms = sorted((m for m in moves if m.token == token and m.detected_at <= t and m.kind in ("buy", "sell")),
                key=lambda m: m.time)
    q = {w for w, v in wallets.items() if v.state in S.ELIGIBLE}
    qb = [m for m in ms if m.kind == "buy" and m.wallet in q]
    qs = [m for m in ms if m.kind == "sell" and m.wallet in q]
    buyers = {m.wallet for m in qb}
    sellers = {m.wallet for m in qs}
    indep = clustering.independent_count(buyers) if clustering is not None else float(len(buyers))
    groups: dict[str, float] = {}
    for m in qb:
        g = clustering.member_of.get(m.wallet, m.wallet) if clustering is not None else m.wallet
        groups[g] = groups.get(g, 0.0) + float(m.quote_usd or 0)
    tot = sum(groups.values())
    hhi = sum((v / tot) ** 2 for v in groups.values()) if tot > 0 else None
    qw = 0.0
    for m in qb:
        v = wallets.get(m.wallet)
        quality = ((v.score or 50.0) / 100.0) if v else 0.5
        qw += quality * _size_w(float(m.quote_usd) if m.quote_usd is not None else None)
    buy_usd = sum(float(m.quote_usd or 0) for m in qb)
    sell_usd = sum(float(m.quote_usd or 0) for m in qs)
    buckets = {int(m.time.timestamp() // (PERSIST_BUCKET_MIN * 60)) for m in qb}
    first = qb[0].time if qb else None
    entry_mins = [(m.time - launch_at).total_seconds() / 60 for m in qb] if launch_at else []
    cps = [wallets[w].copyability for w in buyers if wallets.get(w) and wallets[w].copyability is not None]
    return {
        "token": token, "as_of": t.isoformat(),
        "qualified_buy_count": len(qb), "qualified_buyers": len(buyers),
        "independent_buyers": indep, "quality_weighted_accumulation": round(qw, 4),
        "qualified_buy_usd": round(buy_usd, 2), "qualified_sell_usd": round(sell_usd, 2),
        "net_flow_usd": round(buy_usd - sell_usd, 2),
        "selling_pressure": round(sell_usd / (buy_usd + sell_usd), 4) if buy_usd + sell_usd > 0 else None,
        "qualified_sellers": len(sellers), "cluster_concentration_hhi": round(hhi, 4) if hhi is not None else None,
        "persistence_buckets": len(buckets),
        "entry_minutes_after_launch": {"min": round(min(entry_mins), 2), "median": round(statistics.median(entry_mins), 2),
                                       "max": round(max(entry_mins), 2)} if entry_mins else None,
        "minutes_since_first_qualified_entry": round((t - first).total_seconds() / 60, 2) if first else None,
        "mean_copyability": round(statistics.fmean(cps), 4) if cps else None,
        "consensus": round(indep * (statistics.fmean([wallets[w].confidence or 0 for w in buyers]) if buyers else 0), 4),
        "all_buyers": len({m.wallet for m in ms if m.kind == "buy"}),
        "evidence_txs": [m.tx_hash for m in qb[:10]],
        "qualified_buyer_wallets": sorted(buyers),
    }


def sm_score_v2(acc: dict[str, Any], wallets: dict[str, WalletView], *, data_missing: bool = False) -> dict[str, Any]:
    """Components in [0, 1] with evidence; the total is a weighted mean x 100 over the available components."""
    buyers = acc["qualified_buyers"]
    c: dict[str, float | None] = {}
    ev: dict[str, str] = {}
    bw = [w for w in acc.get("qualified_buyer_wallets", []) if w in wallets]
    qs = [wallets[w].score for w in bw if wallets[w].score is not None]
    c["wallet_quality"] = (statistics.fmean(qs) / 100.0) if (buyers and qs) else (0.0 if not buyers else None)
    ev["wallet_quality"] = f"{len(qs)} eligible wallets with a score"
    ind = acc["independent_buyers"]
    c["independent_participation"] = 1 - 0.5 ** ind if ind else 0.0
    ev["independent_participation"] = f"{ind} independent buyers ({buyers} wallets)"
    tot = acc["qualified_buy_usd"] + acc["qualified_sell_usd"]
    c["net_accumulation"] = (0.5 + 0.5 * acc["net_flow_usd"] / tot) if tot > 0 else (0.0 if not buyers else 0.5)
    c["persistence"] = min(1.0, acc["persistence_buckets"] / 3.0)
    c["copyability"] = acc["mean_copyability"]
    m = acc["minutes_since_first_qualified_entry"]
    c["entry_freshness"] = 0.5 ** (m / FRESH_HALF_LIFE_MIN) if m is not None else 0.0
    sp = acc["selling_pressure"]
    c["distribution_risk"] = 1.0 - sp if sp is not None else (1.0 if buyers else None)
    confs = [wallets[w].confidence for w in bw if wallets[w].confidence is not None]
    c["data_confidence"] = 0.0 if data_missing else (statistics.fmean(confs) if confs else 0.0)
    avail = {k: v for k, v in c.items() if v is not None}
    w = sum(WEIGHTS[k] for k in avail)
    total = round(100 * sum(WEIGHTS[k] * v for k, v in avail.items()) / w, 2) if w else None
    return {"version": SM_SCORE_VERSION, "score": total, "components": {k: _r(v) for k, v in c.items()},
            "evidence": ev, "weights": WEIGHTS, "calibrated": False,
            "missing": sorted(k for k, v in c.items() if v is None)}


def _r(v: float | None) -> float | None:
    return None if v is None else round(v, 4)
