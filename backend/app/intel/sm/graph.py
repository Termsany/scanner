"""Wallet relationship graph: evidence edges with type, time, source, confidence and references.

Edges are built from reconstructed movements only (no guessing). Every edge has `event_time` (on chain) and
`available_at` (when Sirb learned it); `edges_at(t)` keeps edges available by t, so a historical signal is never
judged with a relationship discovered later. Infrastructure (programs, pool authorities, routers, listed exchange
and bridge addresses, and any address that funds more than FANOUT_INFRA wallets) never creates a relationship.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable, Sequence

from app.intel.features import key
from app.intel.sm.reconstruct import NATIVE, Movement
from app.smart_money import SOLANA_NON_TRADERS

PROGRAMS = {
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
    "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL", "ComputeBudget111111111111111111111111111111",
    "pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ",
}
INFRA_BASE = set(SOLANA_NON_TRADERS) | PROGRAMS
FANOUT_INFRA = 50                 # an address that funded more wallets than this is a distributor / exchange
COORD_WINDOW_S = 60               # two wallets buying (or selling) the same token within this window
COORD_MIN_TOKENS = 3              # ... on at least this many different tokens
MAX_WALLETS_PER_TOKEN = 50        # bound the pairwise work per token (earliest buyers)
MAX_EDGES = 50_000                # hard cap per build


@dataclass
class Edge:
    chain: str
    src: str
    dst: str
    kind: str                     # funding | direct_transfer | coordinated_entry | synchronized_exit | dev_funding
    confidence: float
    event_time: datetime | None
    available_at: datetime
    source: str
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def edge_key(self) -> str:
        a, b = (self.src, self.dst) if self.kind in ("funding", "direct_transfer", "dev_funding") \
            else tuple(sorted((self.src, self.dst)))
        return key(self.chain, a, b, self.kind, (self.event_time or self.available_at).isoformat())

    def row(self) -> dict[str, Any]:
        return {"edge_key": self.edge_key, "chain": self.chain, "src": self.src, "dst": self.dst, "kind": self.kind,
                "confidence": round(self.confidence, 4), "event_time": self.event_time,
                "available_at": self.available_at, "source": self.source, "evidence": self.evidence}


def infra_set(extra: Iterable[str] = ()) -> set[str]:
    return INFRA_BASE | set(extra)


def fanout(moves: Sequence[Movement]) -> dict[str, int]:
    """How many distinct wallets each address sent native SOL to (seen from the receivers' side)."""
    seen: dict[str, set[str]] = defaultdict(set)
    for m in moves:
        if m.kind == "native_in" and m.counterparty:
            seen[m.counterparty].add(m.wallet)
    return {k: len(v) for k, v in seen.items()}


def transfer_edges(moves: Sequence[Movement], infra: set[str], fan: dict[str, int] | None = None) -> list[Edge]:
    fan = fan or fanout(moves)
    out: list[Edge] = []
    first_fund: dict[str, datetime] = {}
    for m in sorted(moves, key=lambda x: x.time):
        cp = m.counterparty
        if not cp or cp == m.wallet or cp in infra or fan.get(cp, 0) > FANOUT_INFRA:
            continue
        if m.kind == "native_in":
            first = m.wallet not in first_fund
            first_fund.setdefault(m.wallet, m.time)
            out.append(Edge(m.chain, cp, m.wallet, "funding", 0.7 if first else 0.5, m.time, m.detected_at,
                            m.source, {"tx": m.tx_hash, "first_funding": first, "asset": NATIVE}))
        elif m.kind == "transfer_in":
            out.append(Edge(m.chain, cp, m.wallet, "direct_transfer", 0.6, m.time, m.detected_at, m.source,
                            {"tx": m.tx_hash, "token": m.token}))
        elif m.kind == "transfer_out":
            out.append(Edge(m.chain, m.wallet, cp, "direct_transfer", 0.6, m.time, m.detected_at, m.source,
                            {"tx": m.tx_hash, "token": m.token}))
    return out


def coordination_edges(moves: Sequence[Movement], window_s: int = COORD_WINDOW_S,
                       min_tokens: int = COORD_MIN_TOKENS) -> list[Edge]:
    """Pairs of wallets that bought (or sold) the same token within `window_s` on >= min_tokens tokens."""
    out: list[Edge] = []
    for side, kind in (("buy", "coordinated_entry"), ("sell", "synchronized_exit")):
        by_tok: dict[str, list[Movement]] = defaultdict(list)
        for m in moves:
            if m.kind == side and m.token:
                by_tok[m.token].append(m)
        pairs: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for tok, ms in by_tok.items():
            first: dict[str, Movement] = {}
            for m in sorted(ms, key=lambda x: x.time):
                first.setdefault(m.wallet, m)
            items = sorted(first.values(), key=lambda x: x.time)[:MAX_WALLETS_PER_TOKEN]
            for i, a in enumerate(items):
                for b in items[i + 1:]:
                    dt = (b.time - a.time).total_seconds()
                    if dt > window_s:
                        break
                    sa, sb = a.quote_usd, b.quote_usd
                    similar = bool(sa and sb and min(sa, sb) / max(sa, sb) >= 0.9)
                    pairs[tuple(sorted((a.wallet, b.wallet)))].append(
                        {"chain": a.chain, "token": tok, "dt_s": dt, "similar_size": similar, "txs": [a.tx_hash, b.tx_hash],
                         "at": max(a.detected_at, b.detected_at), "time": max(a.time, b.time)})
        for (a, b), ev in pairs.items():
            toks = {e["token"] for e in ev}
            if len(toks) < min_tokens:
                continue
            sim = sum(1 for e in ev if e["similar_size"])
            conf = min(0.85, 0.35 + 0.1 * (len(toks) - min_tokens) + 0.05 * sim)
            last = max(e["at"] for e in ev)
            out.append(Edge(ev[0]["chain"], a, b, kind, conf,
                            max(e["time"] for e in ev), last, "reconstruction",
                            {"tokens": sorted(toks)[:20], "n_tokens": len(toks), "similar_sizes": sim,
                             "txs": [t for e in ev[:10] for t in e["txs"]]}))
            if len(out) >= MAX_EDGES:
                return out
    return out


def dev_funding_edges(creator_by_token: dict[str, str], moves: Sequence[Movement], infra: set[str],
                      early_s: int = 600) -> list[Edge]:
    """A token's creator funded (SOL or tokens) a wallet that then bought the token early."""
    funded: dict[tuple[str, str], Movement] = {}
    for m in moves:
        if m.kind in ("native_in", "transfer_in") and m.counterparty:
            funded.setdefault((m.counterparty, m.wallet), m)
    first_buy: dict[tuple[str, str], Movement] = {}
    for m in sorted(moves, key=lambda x: x.time):
        if m.kind == "buy" and m.token:
            first_buy.setdefault((m.token, m.wallet), m)
    out = []
    for (tok, w), b in first_buy.items():
        creator = creator_by_token.get(tok)
        if not creator or creator in infra or creator == w:
            continue
        f = funded.get((creator, w))
        if f is None or f.time > b.time:
            continue
        out.append(Edge(b.chain, creator, w, "dev_funding", 0.8, f.time, max(f.detected_at, b.detected_at),
                        "reconstruction", {"token": tok, "funding_tx": f.tx_hash, "buy_tx": b.tx_hash,
                                           "early": (b.time - f.time).total_seconds() <= early_s}))
    return out


def edges_at(edges: Iterable[Any], t: datetime) -> list[Any]:
    """Only relationships Sirb knew by t."""
    return [e for e in edges if e.available_at <= t]


def build(moves: Sequence[Movement], *, extra_infra: Iterable[str] = (),
          creators: dict[str, str] | None = None) -> list[Edge]:
    infra = infra_set(extra_infra)
    fan = fanout(moves)
    edges = transfer_edges(moves, infra, fan) + coordination_edges(moves)
    if creators:
        edges += dev_funding_edges(creators, moves, infra)
    return edges[:MAX_EDGES]


def window_moves(moves: Sequence[Movement], end: datetime, days: int) -> list[Movement]:
    start = end - timedelta(days=days)
    return [m for m in moves if start <= m.time and m.detected_at <= end]
