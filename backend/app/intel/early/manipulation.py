"""Evidence-based manipulation indicators (detector version mi-1.0.0). Research only; never a verdict of fraud.

Every indicator has: kind, status (observed = the pattern itself is in the data, e.g. a deployer-funded wallet
bought; inferred = a heuristic suspicion, e.g. synchronized timing), severity, confidence, coverage (share of the
window the data covered), an explanation, evidence and the detector version.

False-positive rules (see ANTI_MANIPULATION.md):
  * frequency alone never flags anything: wash trading needs limited net exposure AND a second sign (matching
    sizes, circular flow inside one cluster, or very short holds);
  * wallets labelled market_maker / arbitrage_bot by Smart Money V2 (as of the token's launch) are reported as
    "market making / arbitrage" and their volume is not called wash;
  * same-second / same-slot buying alone is low severity; a bundle needs shared funding or deployer links;
  * a liquidity drop within 10 minutes of graduation is the curve -> pool migration, not a removal.
Organic volume is estimated separately from gross volume, with a range (uncertainty) instead of one number.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Sequence

from app.intel.early import MANIPULATION_VERSION
from app.intel.early.momentum import T
from app.intel.features import key

PUMP_SUPPLY_RAW = 1_000_000_000 * 10 ** 6
MM_CLASSES = {"market_maker", "arbitrage_bot", "mev_sandwich"}
MIGRATION_WINDOW = timedelta(minutes=10)


@dataclass
class Indicator:
    kind: str
    status: str
    severity: str
    confidence: float
    coverage: float
    explanation: str
    evidence: dict[str, Any] = field(default_factory=dict)

    def row(self, chain: str, token: str, observed_at: datetime) -> dict[str, Any]:
        return {"indicator_key": key(MANIPULATION_VERSION, chain, token, self.kind, observed_at.isoformat()),
                "chain": chain, "token_address": token, "kind": self.kind, "status": self.status,
                "observed_at": observed_at, "severity": self.severity, "confidence": round(self.confidence, 3),
                "coverage": round(self.coverage, 3), "explanation": self.explanation[:300],
                "evidence": self.evidence, "version": MANIPULATION_VERSION}


def _sev(x: float, med: float, high: float) -> str:
    return "high" if x >= high else "medium" if x >= med else "low"


# ---- wash / self / circular trading ---------------------------------------------------------------------------
def wash(swaps: Sequence[T], *, member_of: dict[str, str] | None = None, classes: dict[str, set[str]] | None = None,
         coverage: float = 1.0) -> tuple[list[Indicator], dict[str, Any]]:
    member_of = member_of or {}
    classes = classes or {}
    sw = sorted([t for t in swaps if t.kind == "swap" and t.wallet and t.side], key=lambda t: t.ts)
    gross = sum(t.quote_raw or 0 for t in sw)
    out: list[Indicator] = []
    if not sw or not gross:
        return out, {"available": False, "reason": "no wallet-level swaps", "gross_lamports": gross}
    ent: dict[str, list[T]] = defaultdict(list)
    for t in sw:
        ent[member_of.get(t.wallet, t.wallet)].append(t)
    flagged_matched = 0
    suspicious_matched = 0
    mm_volume = 0
    flagged: list[dict[str, Any]] = []
    for e, ts in ent.items():
        b = sum(t.quote_raw or 0 for t in ts if t.side > 0)
        s = sum(t.quote_raw or 0 for t in ts if t.side < 0)
        g = b + s
        if not b or not s:
            continue
        matched = 2 * min(b, s)
        net_ratio = abs(b - s) / g
        wallets = {t.wallet for t in ts}
        if any(classes.get(w, set()) & MM_CLASSES for w in wallets):
            mm_volume += g
            continue
        # holds: each sell after the entity's previous buy
        holds, last_buy = [], None
        for t in ts:
            if t.side > 0:
                last_buy = t.ts
            elif last_buy is not None:
                holds.append((t.ts - last_buy).total_seconds())
        sizes = [t.quote_raw for t in ts if t.quote_raw]
        rep = 0
        for i, a in enumerate(sizes):
            if any(abs(a - c) <= max(1, a // 100) for c in sizes[i + 1:]):
                rep += 1
        bw, sw_ = {t.wallet for t in ts if t.side > 0}, {t.wallet for t in ts if t.side < 0}
        circular = len(wallets) >= 2 and bool(bw - sw_) and bool(sw_ - bw)
        signs = []
        if rep >= 3:
            signs.append("repeated matching sizes")
        if holds and statistics.median(holds) <= 30 and len(holds) >= 3:
            signs.append("repeated short holds")
        if circular:
            signs.append("opposite sides by wallets of one cluster")
        if net_ratio < 0.1 and len(ts) >= 4:
            suspicious_matched += matched
            if signs:
                flagged_matched += matched
                same_w_same_s = any(a.wallet == c.wallet and a.side != c.side and abs((a.ts - c.ts).total_seconds())
                                    <= 1 for a, c in zip(ts, ts[1:]))
                kind = "circular_trading" if circular else "self_trading" if same_w_same_s else "wash_trading"
                share = g / gross
                flagged.append({"entity": e, "wallets": sorted(wallets)[:10], "gross_lamports": g,
                                "net_ratio": round(net_ratio, 4), "signs": signs, "share_of_volume": round(share, 4)})
                out.append(Indicator(kind, "inferred", _sev(share, 0.1, 0.3), min(0.9, 0.4 + 0.15 * len(signs)),
                                     coverage, f"Entity traded both sides with <10% net exposure ({len(ts)} trades, "
                                     f"{share:.0%} of volume); signs: {', '.join(signs)}.",
                                     {"entity": e, "wallets": sorted(wallets)[:10], "trades": len(ts),
                                      "net_ratio": round(net_ratio, 4), "signs": signs, "matched_lamports": matched}))
    top = sorted((sum(t.quote_raw or 0 for t in ts) for ts in ent.values()), reverse=True)
    top2 = sum(top[:2]) / gross
    if top2 >= 0.6 and len(ent) >= 3:
        out.append(Indicator("artificial_volume", "inferred", _sev(top2, 0.6, 0.8), 0.5, coverage,
                             f"Two entities made {top2:.0%} of the observed volume.",
                             {"top2_share": round(top2, 4), "entities": len(ent)}))
    organic_low = max(gross - suspicious_matched - mm_volume, 0)
    organic_mid = max(gross - flagged_matched - mm_volume, 0)
    return out, {"available": True, "gross_lamports": gross, "organic_estimate_lamports": organic_mid,
                 "organic_range_lamports": [organic_low, gross - flagged_matched],
                 "market_making_lamports": mm_volume, "flagged_entities": flagged[:10], "entities": len(ent),
                 "cluster_data": bool(member_of),
                 "uncertainty": "range: low end removes all balanced round trips, high end only flagged ones"}


# ---- bundles, snipers, insiders --------------------------------------------------------------------------------
def bundle(swaps: Sequence[T], launch_at: datetime, *, deployer: str | None = None,
           funded_by: dict[str, set[str]] | None = None, member_of: dict[str, str] | None = None,
           window_s: int = 10, coverage: float = 1.0) -> tuple[list[Indicator], dict[str, Any]]:
    funded_by = funded_by or {}
    member_of = member_of or {}
    early = sorted([t for t in swaps if t.kind == "swap" and t.side > 0 and t.wallet
                    and launch_at <= t.ts <= launch_at + timedelta(seconds=window_s)], key=lambda t: t.ts)
    if not early:
        return [], {"available": False, "reason": "no early buyer wallets observed"}
    by_sec: dict[int, set[str]] = defaultdict(set)
    for t in early:
        by_sec[int(t.ts.timestamp())].add(t.wallet)
    sync = max(len(v) for v in by_sec.values())
    wallets = sorted({t.wallet for t in early})
    dev_funded = [w for w in wallets if deployer and deployer in funded_by.get(w, set())]
    fcount: dict[str, int] = defaultdict(int)
    for w in wallets:
        for f in funded_by.get(w, set()):
            fcount[f] += 1
    shared = [w for w in wallets if any(fcount[f] >= 2 for f in funded_by.get(w, set()))]
    tok = sum(t.token_raw or 0 for t in early)
    q = sum(t.quote_raw or 0 for t in early)
    ent = {member_of.get(w, w) for w in wallets}
    ev = {"early_window_s": window_s, "buyers": len(wallets), "max_same_second": sync, "dev_funded": dev_funded[:10],
          "shared_funder_wallets": shared[:10], "entities": len(ent), "quote_lamports": q, "token_raw": tok}
    out: list[Indicator] = []
    if dev_funded:
        out.append(Indicator("bundled_launch", "observed", _sev(len(dev_funded), 2, 4), 0.85, coverage,
                             f"{len(dev_funded)} early buyers were funded by the deployer (on-chain funding edges).",
                             ev))
    elif len(shared) >= 3:
        out.append(Indicator("bundled_launch", "inferred", _sev(len(shared), 3, 6), 0.6, coverage,
                             f"{len(shared)} early buyers share funders.", ev))
    elif sync >= 4:
        out.append(Indicator("bundled_launch", "inferred", "low", 0.3, coverage,
                             f"{sync} buys in the same second right after launch (timing alone is not proof).", ev))
    return out, {"available": True, **ev}


def concentration(swaps: Sequence[T], launch_at: datetime, as_of: datetime, *, member_of: dict[str, str] | None = None,
                  dev_linked: set[str] | None = None, early_s: int = 30, supply_raw: int = PUMP_SUPPLY_RAW,
                  coverage: float = 1.0) -> tuple[list[Indicator], dict[str, Any]]:
    """Supply shares from observed swap token amounts (PumpPortal: provider floats -> approximate)."""
    member_of = member_of or {}
    dev_linked = dev_linked or set()
    sw = sorted([t for t in swaps if t.kind == "swap" and t.wallet and t.ts <= as_of], key=lambda t: t.ts)
    if not sw or not any(t.token_raw for t in sw):
        return [], {"available": False, "reason": "no token amounts per wallet observed"}
    early_cut = launch_at + timedelta(seconds=early_s)
    pos: dict[str, int] = defaultdict(int)
    early_ent: set[str] = set()
    at_early: dict[str, int] = {}
    for t in sw:
        e = member_of.get(t.wallet, t.wallet)
        pos[e] += t.side * int(t.token_raw or 0)
        if t.side > 0 and t.ts <= early_cut:
            early_ent.add(e)
        if t.ts <= early_cut:
            at_early = dict(pos)
    held = {e: max(v, 0) for e, v in pos.items()}
    early_now = sum(held[e] for e in early_ent)
    early_then = sum(max(at_early.get(e, 0), 0) for e in early_ent)
    top = sorted(held.values(), reverse=True)
    dev_ent = {member_of.get(w, w) for w in dev_linked}
    dev = sum(held.get(e, 0) for e in dev_ent)
    # coordinated selling: >= 3 early entities selling within the same 60 s
    sells = [(t.ts, member_of.get(t.wallet, t.wallet)) for t in sw if t.side < 0
             and member_of.get(t.wallet, t.wallet) in early_ent]
    coord = 0
    for i, (ts, _e) in enumerate(sells):
        ents = {e for t2, e in sells[i:] if (t2 - ts).total_seconds() <= 60}
        coord = max(coord, len(ents))
    res = {"available": True, "approximate": True, "supply_raw": supply_raw,
           "early_entities": len(early_ent), "early_supply_share_at_30s": round(early_then / supply_raw, 4),
           "early_supply_share_now": round(early_now / supply_raw, 4),
           "top_entity_share": round(top[0] / supply_raw, 4) if top else None,
           "top5_entity_share": round(sum(top[:5]) / supply_raw, 4) if top else None,
           "developer_share": round(dev / supply_raw, 4) if dev_ent else None,
           "coordinated_sellers_60s": coord, "cluster_adjusted": bool(member_of)}
    out: list[Indicator] = []
    if early_then / supply_raw >= 0.2:
        out.append(Indicator("sniper_concentration", "observed", _sev(early_then / supply_raw, 0.2, 0.4), 0.7,
                             coverage, f"Buyers in the first {early_s}s took {early_then / supply_raw:.0%} of supply.",
                             res))
    if top and top[0] / supply_raw >= 0.1:
        out.append(Indicator("holder_concentration", "observed", _sev(top[0] / supply_raw, 0.1, 0.2), 0.6,
                             coverage, f"One entity holds about {top[0] / supply_raw:.0%} of supply (from observed "
                             "trades; transfers are not seen).", res))
    if dev_ent and dev / supply_raw >= 0.05:
        out.append(Indicator("developer_accumulation", "observed", _sev(dev / supply_raw, 0.05, 0.15), 0.75,
                             coverage, f"Deployer-linked wallets hold about {dev / supply_raw:.0%} of supply.", res))
    if coord >= 3:
        out.append(Indicator("coordinated_distribution", "inferred", _sev(coord, 3, 5), 0.5, coverage,
                             f"{coord} early entities sold within 60 seconds of each other.", res))
    return out, res


# ---- liquidity --------------------------------------------------------------------------------------------------
def liquidity(events: Sequence[dict[str, Any]], states: Sequence[T], *, graduated_at: datetime | None,
              volume_lamports: int | None = None, coverage: float = 1.0) -> tuple[list[Indicator], dict[str, Any]]:
    """events: LIQUIDITY_ADDED / LIQUIDITY_REMOVED rows as dicts (kind, at, data); states: curve_state ticks."""
    out: list[Indicator] = []
    rem = [e for e in events if e["kind"] == "LIQUIDITY_REMOVED"]
    add = [e for e in events if e["kind"] == "LIQUIDITY_ADDED"]
    migration, suspicious = [], []
    for e in rem:
        if graduated_at is not None and abs(e["at"] - graduated_at) <= MIGRATION_WINDOW:
            migration.append(e)
        else:
            suspicious.append(e)
    if suspicious:
        d = max(float((e.get("data") or {}).get("drop_pct") or 0) for e in suspicious)
        out.append(Indicator("rapid_liquidity_removal", "inferred", _sev(d, 50, 80), 0.6, coverage,
                             f"Liquidity fell {d:.0f}% between two provider readings (not a graduation).",
                             {"events": [{"at": e["at"].isoformat(), **(e.get("data") or {})} for e in suspicious][:5]}))
    cycles = min(len(add), len(rem))
    if cycles >= 2 and not migration:
        out.append(Indicator("liquidity_cycling", "inferred", _sev(cycles, 2, 4), 0.5, coverage,
                             f"{cycles} liquidity add / remove cycles.", {"adds": len(add), "removes": len(rem)}))
    st = sorted([s for s in states if s.liq_raw is not None], key=lambda s: s.ts)
    drop = None
    for i, a in enumerate(st):
        for b in st[i + 1:]:
            if (b.ts - a.ts).total_seconds() > 60:
                break
            if a.liq_raw and b.liq_raw < a.liq_raw:
                drop = max(drop or 0.0, 1 - b.liq_raw / a.liq_raw)
    if drop is not None and drop >= 0.3:
        out.append(Indicator("liquidity_deterioration", "observed", _sev(drop, 0.3, 0.6), 0.8, coverage,
                             f"The curve's SOL reserve fell {drop:.0%} within 60 seconds (heavy selling).",
                             {"max_drop_60s": round(drop, 4)}))
    liq_now = st[-1].liq_raw if st else None
    res = {"migrations": len(migration), "suspicious_removals": len(suspicious), "add_remove_cycles": cycles,
           "max_reserve_drop_60s": round(drop, 4) if drop is not None else None,
           "volume_to_liquidity": round(volume_lamports / liq_now, 4) if volume_lamports and liq_now else None,
           "lp_concentration": {"available": False, "reason": "LP holder lists are not in any open feed"}}
    return out, res


def detect(swaps: Sequence[T], states: Sequence[T], liq_events: Sequence[dict[str, Any]], *, launch_at: datetime | None,
           as_of: datetime, graduated_at: datetime | None = None, member_of: dict[str, str] | None = None,
           funded_by: dict[str, set[str]] | None = None, classes: dict[str, set[str]] | None = None,
           deployer: str | None = None, dev_linked: set[str] | None = None, coverage: float = 1.0
           ) -> tuple[list[Indicator], dict[str, Any]]:
    ind: list[Indicator] = []
    w_ind, w = wash(swaps, member_of=member_of, classes=classes, coverage=coverage)
    ind += w_ind
    summary: dict[str, Any] = {"volume": w}
    if launch_at is not None:
        b_ind, b = bundle(swaps, launch_at, deployer=deployer, funded_by=funded_by, member_of=member_of,
                          coverage=coverage)
        c_ind, c = concentration(swaps, launch_at, as_of, member_of=member_of,
                                 dev_linked=(dev_linked or set()) | ({deployer} if deployer else set()),
                                 coverage=coverage)
        ind += b_ind + c_ind
        summary.update({"bundle": b, "concentration": c})
    else:
        summary.update({"bundle": {"available": False, "reason": "launch time unknown"},
                        "concentration": {"available": False, "reason": "launch time unknown"}})
    l_ind, li = liquidity(liq_events, states, graduated_at=graduated_at,
                          volume_lamports=w.get("gross_lamports"), coverage=coverage)
    ind += l_ind
    summary["liquidity"] = li
    summary["coverage"] = coverage
    return ind, summary
