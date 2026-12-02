"""Explainable wallet clustering from confidence-weighted evidence edges.

Pair evidence: per evidence type the strongest edge counts, repeated funding adds a little, and the types combine
as independent evidence: p = 1 - prod(1 - c_type). Two wallets are LINKED only when p >= LINK_P and the evidence
comes from at least two different types, or from repeated direct funding / direct transfers between them. A single
shared funder is never enough, and funders that fund more than FANOUT_INFRA wallets are ignored (exchanges,
bridges, distribution wallets). Pairs with p >= UNCERTAIN_P that are not linked are kept as UNCERTAIN.

A cluster says "these wallets are probably controlled together or coordinate", with the evidence. It never says
who owns them, and it is not, by itself, evidence of wrongdoing.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Sequence

from app.intel.features import key
from app.intel.sm import CLUSTER_VERSION
from app.intel.sm.graph import FANOUT_INFRA

LINK_P = 0.8
UNCERTAIN_P = 0.5
SHARED_FUNDER_C = 0.45
STRONG_SINGLE = {"funding", "direct_transfer"}     # repeated (>= 2 edges) direct links may link on their own


@dataclass
class PairEvidence:
    a: str
    b: str
    by_kind: dict[str, float] = field(default_factory=dict)
    count: dict[str, int] = field(default_factory=dict)
    refs: list[dict[str, Any]] = field(default_factory=list)

    @property
    def p(self) -> float:
        q = 1.0
        for k, c in self.by_kind.items():
            bonus = min(0.15, 0.05 * (self.count.get(k, 1) - 1)) if k in STRONG_SINGLE else 0.0
            q *= 1.0 - min(0.95, c + bonus)
        return round(1.0 - q, 6)

    @property
    def linked(self) -> bool:
        if self.p < LINK_P:
            return False
        if len(self.by_kind) >= 2:
            return True
        k = next(iter(self.by_kind))
        return k in STRONG_SINGLE and self.count.get(k, 0) >= 2


def pair_evidence(edges: Iterable[Any], infra: set[str] | None = None) -> dict[tuple[str, str], PairEvidence]:
    infra = infra or set()
    pairs: dict[tuple[str, str], PairEvidence] = {}
    funders: dict[str, set[str]] = defaultdict(set)

    def add(a: str, b: str, kind: str, c: float, ref: dict[str, Any]) -> None:
        if a == b or a in infra or b in infra:
            return
        k = tuple(sorted((a, b)))
        pe = pairs.setdefault(k, PairEvidence(k[0], k[1]))
        pe.by_kind[kind] = max(pe.by_kind.get(kind, 0.0), c)
        pe.count[kind] = pe.count.get(kind, 0) + 1
        if len(pe.refs) < 12:
            pe.refs.append(ref)

    for e in edges:
        ref = {"kind": e.kind, "confidence": e.confidence, "at": e.available_at.isoformat(),
               "evidence": e.evidence}
        if e.kind == "funding":
            funders[e.src].add(e.dst)
        add(e.src, e.dst, e.kind, e.confidence, ref)
    for f, kids in funders.items():
        if f in infra or len(kids) > FANOUT_INFRA or len(kids) < 2:
            continue
        ks = sorted(kids)
        for i, a in enumerate(ks):
            for b in ks[i + 1:]:
                add(a, b, "shared_funder", SHARED_FUNDER_C, {"kind": "shared_funder", "funder": f,
                                                              "funded": len(kids)})
    return pairs


class _UF:
    def __init__(self) -> None:
        self.p: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb)] = min(ra, rb)


@dataclass
class Clustering:
    as_of: datetime
    clusters: list[dict[str, Any]]
    member_of: dict[str, str]
    uncertain: list[dict[str, Any]]
    version: str = CLUSTER_VERSION

    def independent_count(self, wallets: Iterable[str]) -> float:
        """Effective number of independent wallets: one per cluster, minus half of each uncertain link
        between two different groups (never below 1 when any wallet is given)."""
        ws = set(wallets)
        if not ws:
            return 0.0
        groups = {self.member_of.get(w, w) for w in ws}
        n = float(len(groups))
        seen = set()
        for u in self.uncertain:
            a, b = u["a"], u["b"]
            if a in ws and b in ws:
                ga, gb = self.member_of.get(a, a), self.member_of.get(b, b)
                pair = tuple(sorted((ga, gb)))
                if ga != gb and pair not in seen:
                    seen.add(pair)
                    n -= 0.5 * u["p"]
        return round(max(1.0, n), 4)


def cluster(edges: Sequence[Any], as_of: datetime, infra: set[str] | None = None) -> Clustering:
    """Cluster with only the edges available by `as_of`."""
    usable = [e for e in edges if e.available_at <= as_of]
    pairs = pair_evidence(usable, infra)
    uf = _UF()
    uncertain = []
    for (a, b), pe in pairs.items():
        if pe.linked:
            uf.union(a, b)
        elif pe.p >= UNCERTAIN_P:
            uncertain.append({"a": a, "b": b, "p": round(pe.p, 4), "kinds": sorted(pe.by_kind)})
    groups: dict[str, list[str]] = defaultdict(list)
    for x in list(uf.p):
        groups[uf.find(x)].append(x)
    clusters = []
    member_of: dict[str, str] = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        ms = sorted(members)
        ck = key(*ms)
        links = [pe for (a, b), pe in pairs.items() if pe.linked and a in ms and b in ms]
        conf = round(min(pe.p for pe in links), 4) if links else 0.0
        kinds: dict[str, int] = defaultdict(int)
        for pe in links:
            for k in pe.by_kind:
                kinds[k] += 1
        clusters.append({"cluster_key": ck, "members": ms, "size": len(ms), "confidence": conf,
                         "evidence": {"links": len(links), "kinds": dict(kinds),
                                      "refs": [r for pe in links[:5] for r in pe.refs[:3]]}})
        for m in ms:
            member_of[m] = ck
    clusters.sort(key=lambda c: (-c["size"], c["cluster_key"]))
    return Clustering(as_of, clusters, member_of, uncertain)


def diff(prev: Sequence[dict[str, Any]], cur: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Cluster history: for each current cluster, new / same / grew / merge (of several earlier clusters), and
    for earlier clusters that broke apart, split."""
    old_of = {m: c["cluster_key"] for c in prev for m in c["members"]}
    out: dict[str, dict[str, Any]] = {}
    for c in cur:
        sources = {old_of[m] for m in c["members"] if m in old_of}
        if not sources:
            out[c["cluster_key"]] = {"change": "new"}
        elif len(sources) > 1:
            out[c["cluster_key"]] = {"change": "merge", "from": sorted(sources)}
        else:
            (src,) = sources
            out[c["cluster_key"]] = {"change": "same" if src == c["cluster_key"] else "grew_or_shrank",
                                     "from": [src]}
    new_of = {m: c["cluster_key"] for c in cur for m in c["members"]}
    for c in prev:
        dests = {new_of.get(m) for m in c["members"]}
        if len(dests - {None}) > 1 or (None in dests and len(dests) > 1):
            for d in dests - {None}:
                rec = out.setdefault(d, {"change": "split"})
                rec.setdefault("split_from", []).append(c["cluster_key"])
    return out
