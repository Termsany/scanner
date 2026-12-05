"""Developer / insider risk indicators for a token. Each indicator is a measurable fact with a confidence level,
the evidence behind it, and a plain-language reading that separates "worth a look" from "proven". Early buying is
normal; these indicators flag patterns that often go with coordinated insiders, not guilt.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Sequence

from app.intel.features import key
from app.intel.sm.reconstruct import Movement

EARLY_S = 300
COORD_SELL_S = 300


@dataclass
class Indicator:
    name: str
    value: float | None
    confidence: str
    evidence: dict[str, Any]
    reading: str

    def row(self, chain: str, token: str, at: datetime) -> dict[str, Any]:
        return {"signal_key": key(chain, token, self.name, at.isoformat()), "chain": chain, "token_address": token,
                "indicator": self.name, "value": self.value, "confidence": self.confidence,
                "evidence": {**self.evidence, "reading": self.reading}, "observed_at": at}


def indicators(token: str, moves: Sequence[Movement], *, as_of: datetime, launch_at: datetime | None,
               creator: str | None = None, supply_raw: int | None = None, edges: Sequence[Any] = (),
               member_of: dict[str, str] | None = None, creator_launches_7d: int | None = None) -> list[Indicator]:
    """moves: movements of any wallets in this token known by as_of; edges: graph edges available by as_of."""
    ms = [m for m in moves if m.token == token and m.detected_at <= as_of]
    edges = [e for e in edges if e.available_at <= as_of]
    member_of = member_of or {}
    out: list[Indicator] = []
    buys = sorted((m for m in ms if m.kind == "buy"), key=lambda m: m.time)
    early = [m for m in buys if launch_at is not None and (m.time - launch_at).total_seconds() <= EARLY_S]
    early_wallets = {m.wallet for m in early}

    if creator:
        funded = {e.dst: e for e in edges if e.src == creator and e.kind in ("funding", "dev_funding", "direct_transfer")}
        hit = sorted(early_wallets & set(funded))
        if hit:
            out.append(Indicator("creator_funded_early_buyers", float(len(hit)),
                                 "high" if len(hit) >= 3 else "medium",
                                 {"wallets": hit[:20], "edges": [funded[w].evidence for w in hit[:5]]},
                                 "early buyers received funds from the token's creator before buying"))
        sent = [m for m in ms if m.kind == "transfer_in" and m.counterparty == creator]
        if sent:
            sellers = {m.wallet for m in ms if m.kind == "sell"} & {m.wallet for m in sent}
            out.append(Indicator("creator_transfers", float(len(sent)), "medium" if sellers else "low",
                                 {"recipients": sorted({m.wallet for m in sent})[:20],
                                  "recipients_who_sold": sorted(sellers)[:20]},
                                 "the creator sent tokens to other wallets" + (" that later sold" if sellers else "")))
    if supply_raw and early:
        share = sum(m.raw for m in early) / supply_raw
        if share >= 0.2:
            out.append(Indicator("early_concentration", round(share, 4), "medium" if share >= 0.4 else "low",
                                 {"early_buyers": len(early_wallets), "window_s": EARLY_S},
                                 "a large share of supply was bought in the first minutes; common on launches, "
                                 "only meaningful together with other indicators"))
    # coordinated selling: >= 3 wallets of one cluster selling within COORD_SELL_S
    sells_by_cluster: dict[str, list[Movement]] = defaultdict(list)
    for m in ms:
        if m.kind == "sell" and m.wallet in member_of:
            sells_by_cluster[member_of[m.wallet]].append(m)
    for ck, ss in sells_by_cluster.items():
        ss.sort(key=lambda m: m.time)
        for i in range(len(ss)):
            win = [m for m in ss[i:] if m.time - ss[i].time <= timedelta(seconds=COORD_SELL_S)]
            if len({m.wallet for m in win}) >= 3:
                out.append(Indicator("coordinated_selling", float(len({m.wallet for m in win})), "medium",
                                     {"cluster": ck, "txs": [m.tx_hash for m in win][:10]},
                                     "several wallets of one cluster sold within minutes of each other"))
                break
    if creator_launches_7d is not None and creator_launches_7d >= 3:
        out.append(Indicator("repeated_launches", float(creator_launches_7d),
                             "medium" if creator_launches_7d >= 5 else "low", {"window_days": 7},
                             "the creator launched several tokens in a week"))
    return out


def risk_level(inds: Sequence[Indicator]) -> str:
    if any(i.confidence == "high" for i in inds) or sum(1 for i in inds if i.confidence == "medium") >= 2:
        return "elevated"
    if inds:
        return "watch"
    return "none_detected"
