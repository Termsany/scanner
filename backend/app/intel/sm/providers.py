"""Provider protection for research workloads: a shared per-minute budget that keeps a reserve for the scanner,
a circuit breaker, and data-freshness tracking.

SharedBudget counts every call of a provider in one Redis window per minute (Cache.incr; in-memory fallback when
Redis is not configured). Research may only take a slot while the window still has `reserve` slots left for
scanner-critical calls; the scanner itself never waits on research. CircuitBreaker stops calling a provider after
repeated failures and probes again after a cool-down.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable


@dataclass
class SharedBudget:
    cache: Any                      # app.cache.Cache
    name: str
    per_minute: int
    reserve: int                    # slots per minute kept for the scanner (priority)
    clock: Callable[[], float] = time.time

    def _key(self) -> str:
        return f"intel:budget:{self.name}:{int(self.clock() // 60)}"

    async def try_take(self, priority: str = "research") -> bool:
        """A slot now or False (never waits). Research stops at per_minute - reserve; scanner at per_minute."""
        limit = self.per_minute if priority == "scanner" else max(0, self.per_minute - self.reserve)
        if await self.used() >= limit:          # a refused try never uses a slot up
            return False
        n = await self.cache.incr(self._key(), 120)
        return n <= limit

    async def used(self) -> int:
        v = await self.cache.get_json(self._key())
        return int(v or 0)


@dataclass
class CircuitBreaker:
    failures_to_open: int = 5
    cooldown_s: float = 300.0
    clock: Callable[[], float] = time.monotonic
    failures: int = 0
    opened_at: float | None = None
    trips: int = 0

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        if self.clock() - self.opened_at >= self.cooldown_s:
            return "half_open"
        return "open"

    def allow(self) -> bool:
        return self.state != "open"

    def success(self) -> None:
        self.failures = 0
        self.opened_at = None

    def failure(self) -> None:
        self.failures += 1
        if self.state == "half_open" or self.failures >= self.failures_to_open:
            self.opened_at = self.clock()
            self.trips += 1


@dataclass
class Freshness:
    """Last successful sync per (source, key); stale when older than max_age_s."""

    max_age_s: float
    last: dict[str, datetime] = field(default_factory=dict)

    def mark(self, k: str, at: datetime | None = None) -> None:
        self.last[k] = at or datetime.now(timezone.utc)

    def age_s(self, k: str, now: datetime | None = None) -> float | None:
        t = self.last.get(k)
        return None if t is None else ((now or datetime.now(timezone.utc)) - t).total_seconds()

    def stale(self, k: str, now: datetime | None = None) -> bool:
        a = self.age_s(k, now)
        return a is None or a > self.max_age_s
