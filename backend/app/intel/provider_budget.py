"""Static research allocations per data provider, circuit breakers and usage accounting (single-VPS research stack).

The research stack shares the production host's public IP. Providers count requests per IP (or per key), so a
separate Redis does NOT mean a separate quota: production's own counters live in production Redis, which the
research stack cannot see. Research therefore takes a small, fixed slice of each provider's limit, never borrows
production's headroom, stops at the first sign of trouble (circuit breaker) and records every refusal.
See docs/intelligence/PROVIDER_BUDGETS.md for the numbers and their sources.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass(frozen=True)
class Allocation:
    provider: str
    limit_per_min: float | None       # provider's published / observed limit per IP (None: unknown -> 0 for research)
    research_per_min: int             # the research stack's static allocation (never more)
    workloads: tuple[str, ...]        # research workloads that may use it
    note: str = ""


ALLOCATIONS: dict[str, Allocation] = {
    "dexscreener": Allocation("dexscreener", 300, 20, ("outcomes",),
                              "token/pair endpoints; production scanner, alerts and prices come first"),
    "geckoterminal": Allocation("geckoterminal", 30, 2, ("backtest",),
                                "public API per IP; production's shared gecko:calls counter is not visible here"),
    "solana_rpc": Allocation("solana_rpc", 600, 10, ("early", "smart_money"),
                             "public mainnet RPC (100 / 10 s per IP); never the trading RPC"),
    "helius": Allocation("helius", None, 0, (), "production key; research never holds it"),
    "jupiter": Allocation("jupiter", 60, 0, ("alpha_v2",), "keyless lite API; quotes stay off in every profile"),
    "pumpportal": Allocation("pumpportal", None, 0, (),
                             "websocket per IP; research gets the feed only through the production hand-over"),
    "birdeye": Allocation("birdeye", None, 0, (), "the scanner's discovery budget; research never calls it"),
}


def research_allocation(provider: str) -> int:
    a = ALLOCATIONS.get(provider)
    return a.research_per_min if a else 0


class BreakerOpen(Exception):
    pass


class QuotaRefused(Exception):
    pass


@dataclass
class CircuitBreaker:
    """CLOSED -> OPEN after `threshold` consecutive failures (429 counts double); OPEN for `open_s`, doubling on
    every failed probe up to `max_open_s`; then HALF_OPEN lets one probe through."""
    threshold: int = 3
    open_s: float = 60.0
    max_open_s: float = 900.0
    clock: Callable[[], float] = time.monotonic
    state: str = "CLOSED"
    failures: float = 0.0
    opened_at: float = 0.0
    cur_open_s: float = 0.0
    trips: int = 0

    def allow(self) -> bool:
        if self.state == "OPEN":
            if self.clock() - self.opened_at >= self.cur_open_s:
                self.state = "HALF_OPEN"
                return True
            return False
        return True

    def success(self) -> None:
        self.state = "CLOSED"
        self.failures = 0.0
        self.cur_open_s = 0.0

    def failure(self, rate_limited: bool = False) -> None:
        self.failures += 2.0 if rate_limited else 1.0
        if self.state == "HALF_OPEN":
            self._trip(min(self.max_open_s, max(self.open_s, self.cur_open_s * 2)))
        elif self.failures >= self.threshold:
            self._trip(self.open_s)

    def _trip(self, s: float) -> None:
        self.state = "OPEN"
        self.opened_at = self.clock()
        self.cur_open_s = s
        self.trips += 1

    def snapshot(self) -> dict[str, Any]:
        return {"state": self.state, "failures": self.failures, "trips": self.trips, "open_s": self.cur_open_s}


@dataclass
class Governor:
    """One provider's gate for research: allocation per minute (a fixed window), circuit breaker, counters.
    `acquire()` never waits: research skips and records instead of queueing behind a limit."""
    provider: str
    per_min: int
    breaker: CircuitBreaker = field(default_factory=CircuitBreaker)
    clock: Callable[[], float] = time.time
    used: dict[int, int] = field(default_factory=dict)
    refused: dict[str, int] = field(default_factory=lambda: {"quota": 0, "breaker": 0})

    @classmethod
    def for_provider(cls, provider: str, **kw: Any) -> "Governor":
        return cls(provider, research_allocation(provider), **kw)

    def _minute(self) -> int:
        return int(self.clock() // 60)

    def acquire(self) -> None:
        if not self.breaker.allow():
            self.refused["breaker"] += 1
            raise BreakerOpen(f"{self.provider}: circuit open")
        m = self._minute()
        for k in [k for k in self.used if k < m - 1]:
            del self.used[k]
        if self.used.get(m, 0) >= self.per_min:
            self.refused["quota"] += 1
            raise QuotaRefused(f"{self.provider}: research allocation of {self.per_min}/min used")
        self.used[m] = self.used.get(m, 0) + 1

    def share(self) -> float | None:
        """Use in the current minute over the allocation (None when research has no allocation)."""
        if self.per_min <= 0:
            return None
        return round(self.used.get(self._minute(), 0) / self.per_min, 3)

    def snapshot(self) -> dict[str, Any]:
        return {"provider": self.provider, "per_min": self.per_min, "used_this_min": self.used.get(self._minute(), 0),
                "share": self.share(), "refused": dict(self.refused), "breaker": self.breaker.snapshot()}


def quota_share(governors: list[Governor]) -> float | None:
    shares = [s for s in (g.share() for g in governors) if s is not None]
    return max(shares) if shares else None
