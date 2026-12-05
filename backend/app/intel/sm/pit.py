"""Batched point-in-time lookups (one query per batch instead of one per row).

`AsOf` keeps, per key, values sorted by the time they became known; `get(key, t)` is the last value known at or
before t (bisect), so a batch of rows with different decision times reads the same preloaded data without ever
seeing a later value.
"""

from __future__ import annotations

from bisect import bisect_right
from datetime import datetime
from typing import Any, Hashable, Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.intel.features import utc


class AsOf:
    def __init__(self) -> None:
        self._t: dict[Hashable, list[datetime]] = {}
        self._v: dict[Hashable, list[Any]] = {}

    def add(self, k: Hashable, t: datetime, v: Any) -> None:
        self._t.setdefault(k, []).append(t)
        self._v.setdefault(k, []).append(v)

    def freeze(self) -> "AsOf":
        for k in self._t:
            order = sorted(range(len(self._t[k])), key=lambda i: self._t[k][i])
            self._t[k] = [self._t[k][i] for i in order]
            self._v[k] = [self._v[k][i] for i in order]
        return self

    def get(self, k: Hashable, t: datetime, default: Any = None) -> Any:
        ts = self._t.get(k)
        if not ts:
            return default
        i = bisect_right(ts, t)
        return self._v[k][i - 1] if i else default

    def count_before(self, k: Hashable, t: datetime) -> int:
        """How many values for k became known strictly before t."""
        from bisect import bisect_left

        return bisect_left(self._t.get(k, []), t)


async def metrics_index(session: AsyncSession, chain: str, wallets: Iterable[str], until: datetime) -> AsOf:
    """(score, confidence, copyability) per wallet, by metrics time."""
    from app.intel.sm.models import SmWalletMetrics as M

    idx = AsOf()
    ws = sorted(set(wallets))
    for i in range(0, len(ws), 500):
        for w, t, s, c, cp in (await session.execute(select(M.wallet, M.as_of, M.score, M.confidence, M.copyability)
                                                     .where(M.chain == chain, M.wallet.in_(ws[i:i + 500]),
                                                            M.as_of <= until))).all():
            idx.add(w, utc(t), (s, c, cp))
    return idx.freeze()


class ClusterIndex:
    """Clustering snapshots by time; members are loaded once per snapshot that is actually needed."""

    def __init__(self, session: AsyncSession, chain: str, times: list[datetime]) -> None:
        self.session, self.chain, self.times = session, chain, sorted(times)
        self._cache: dict[datetime, Any] = {}

    @classmethod
    async def load(cls, session: AsyncSession, chain: str, until: datetime) -> "ClusterIndex":
        from app.intel.sm.models import SmCluster

        ts = (await session.execute(select(SmCluster.as_of).where(SmCluster.chain == chain,
                                                                  SmCluster.as_of <= until).distinct())).scalars()
        return cls(session, chain, [utc(t) for t in ts])

    async def at(self, t: datetime) -> Any:
        """The Clustering snapshot taken at or before t, or None."""
        i = bisect_right(self.times, t)
        if not i:
            return None
        k = self.times[i - 1]
        if k not in self._cache:
            from app.intel.sm.engine import clustering_at

            self._cache[k] = await clustering_at(self.session, self.chain, k)
        return self._cache[k]
