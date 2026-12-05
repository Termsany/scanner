"""First-buyer intelligence: the first N observed buyers of a new token, judged only with what Sirb knew at launch.

Point in time: wallet registry state, wallet quality / copyability (Smart Money V2 metrics), clustering and funding
edges are all taken as of the token's launch time (`known_at`), never later, so a wallet that only became
"smart" after this token is not counted as smart money here. The buyer list itself is limited to buys observed
by `as_of` within `window_s` of launch.

Coverage: wallets are known only for streamed trades (PumpPortal, for tokens it streams). When no buyer wallets are
available the result says so (available=false) instead of returning zeros.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Sequence

from app.intel.early.momentum import T

ELIGIBLE = ("QUALIFIED", "TRUSTED")


@dataclass
class View:
    state: str | None
    score: float | None = None
    confidence: float | None = None
    copyability: float | None = None


def analyze(ticks: Sequence[T], launch_at: datetime, as_of: datetime, *, n: int = 20, window_s: int = 300,
            views: Callable[[str], View] | None = None, member_of: dict[str, str] | None = None,
            funded_by: dict[str, set[str]] | None = None, deployer: str | None = None,
            dev_linked: set[str] | None = None) -> dict[str, Any]:
    end = min(as_of, launch_at + timedelta(seconds=window_s))
    buys = [t for t in ticks if t.kind == "swap" and t.side > 0 and t.wallet and launch_at <= t.ts <= end]
    buys.sort(key=lambda t: t.ts)
    if not buys:
        return {"available": False, "reason": "no buyer wallets observed (token not streamed, or no buys yet)",
                "n": n, "window_s": window_s}
    first: list[T] = []
    seen: set[str] = set()
    for b in buys:
        if b.wallet not in seen:
            seen.add(b.wallet)
            first.append(b)
        if len(first) >= n:
            break
    wallets = [b.wallet for b in first]
    member_of = member_of or {}
    groups = {member_of.get(w, w) for w in wallets}
    funded_by = funded_by or {}
    dev_linked = set(dev_linked or set())
    if deployer:
        dev_linked.add(deployer)
        dev_linked |= {w for w in wallets if deployer in funded_by.get(w, set())}
    dev_in = [w for w in wallets if w in dev_linked or (deployer and member_of.get(w) and
                                                        member_of.get(w) == member_of.get(deployer))]
    vs = {w: (views(w) if views else View(None)) for w in wallets}
    smart = [w for w in wallets if vs[w].state in ELIGIBLE]
    qual = [vs[w].score for w in wallets if vs[w].score is not None]
    copy = [vs[w].copyability for w in wallets if vs[w].copyability is not None]
    # shared funders among the first buyers (two or more buyers funded by the same wallet)
    funders: dict[str, int] = {}
    for w in wallets:
        for f in funded_by.get(w, set()):
            funders[f] = funders.get(f, 0) + 1
    shared = {f: c for f, c in funders.items() if c >= 2}
    sizes = [b.quote_raw / 1e9 for b in first if b.quote_raw]
    by_group: dict[str, int] = {}
    for b in first:
        g = member_of.get(b.wallet, b.wallet)
        by_group[g] = by_group.get(g, 0) + (b.quote_raw or 0)
    tot = sum(by_group.values())
    gaps = [(b.ts - a.ts).total_seconds() for a, b in zip(first, first[1:])]
    sold = {t.wallet for t in ticks if t.kind == "swap" and t.side < 0 and t.wallet in set(wallets)
            and t.ts <= as_of}
    sell_q = sum(t.quote_raw or 0 for t in ticks if t.kind == "swap" and t.side < 0 and t.wallet in set(wallets)
                 and t.ts <= as_of)
    buy_q = sum(b.quote_raw or 0 for b in buys if b.wallet in set(wallets))
    return {
        "available": True, "n": n, "window_s": window_s, "observed_buyers": len(wallets),
        "point_in_time": "wallet state, metrics, clusters and funding as of launch",
        "smart_money": {"eligible_wallets": len(smart), "share": round(len(smart) / len(wallets), 4),
                        "wallets": smart[:10]},
        "independent": {"entities": len(groups), "wallets": len(wallets),
                        "cluster_data": bool(member_of)},
        "quality": {"known": len(qual), "median_score": round(statistics.median(qual), 2) if qual else None},
        "copyability": {"known": len(copy), "median": round(statistics.median(copy), 4) if copy else None},
        "developer": {"linked_buyers": len(dev_in), "share": round(len(dev_in) / len(wallets), 4),
                      "deployer_known": deployer is not None},
        "concentration": {"top_entity_share": round(max(by_group.values()) / tot, 4) if tot else None,
                          "top3_entity_share": round(sum(sorted(by_group.values(), reverse=True)[:3]) / tot, 4)
                          if tot else None},
        "funding": {"shared_funders": len(shared), "buyers_with_shared_funder":
                    sum(1 for w in wallets if any(f in shared for f in funded_by.get(w, set()))),
                    "funding_data": bool(funded_by)},
        "sizes_sol": {"median": round(statistics.median(sizes), 6) if sizes else None,
                      "max": round(max(sizes), 6) if sizes else None, "n": len(sizes)},
        "timing_s": {"median_gap": round(statistics.median(gaps), 3) if gaps else None,
                     "min_gap": round(min(gaps), 3) if gaps else None,
                     "first_after_launch": round((first[0].ts - launch_at).total_seconds(), 3)},
        "early_selling": {"sellers": len(sold), "share": round(len(sold) / len(wallets), 4),
                          "sell_to_buy": round(sell_q / buy_q, 4) if buy_q else None},
        "wallets": wallets,
    }
