"""Request budgets and exponential backoff for research jobs (they must never starve the scanner's quota)."""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable


class BudgetExhausted(Exception):
    """The job's request budget for this run is spent: checkpoint and stop."""


class RateLimited(Exception):
    """The provider answered 429 (or equivalent)."""

    def __init__(self, retry_after: float | None = None) -> None:
        super().__init__(f"rate limited (retry after {retry_after})")
        self.retry_after = retry_after


@dataclass
class RequestBudget:
    """At most `per_minute` requests in any 60 s window, and `total` for the whole run (None = no cap)."""

    per_minute: int
    total: int | None = None
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
    used: int = 0
    _stamps: list[float] = field(default_factory=list)

    async def take(self) -> None:
        if self.total is not None and self.used >= self.total:
            raise BudgetExhausted(f"budget of {self.total} requests used")
        while True:
            now = self.clock()
            self._stamps = [t for t in self._stamps if now - t < 60.0]
            if len(self._stamps) < max(1, self.per_minute):
                break
            await self.sleep(60.0 - (now - self._stamps[0]) + 0.01)
        self._stamps.append(self.clock())
        self.used += 1


def backoff_delay(attempt: int, base: float = 1.0, cap: float = 60.0, rng: random.Random | None = None) -> float:
    """Exponential backoff with full jitter: uniform(0, min(cap, base * 2**attempt))."""
    hi = min(cap, base * (2 ** attempt))
    return (rng or random).uniform(0, hi)


async def with_backoff(call: Callable[[], Awaitable[Any]], *, budget: RequestBudget | None = None,
                       attempts: int = 5, base: float = 1.0, cap: float = 60.0,
                       sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
                       rng: random.Random | None = None, on_retry: Callable[[int, BaseException], None] | None = None):
    """Run `call` with a budget token per attempt; retry RateLimited / transient errors with backoff."""
    last: BaseException | None = None
    for attempt in range(attempts):
        if budget is not None:
            await budget.take()
        try:
            return await call()
        except BudgetExhausted:
            raise
        except RateLimited as e:
            last = e
            delay = e.retry_after if e.retry_after is not None else backoff_delay(attempt, base, cap, rng)
        except (TimeoutError, ConnectionError, OSError) as e:
            last = e
            delay = backoff_delay(attempt, base, cap, rng)
        if on_retry:
            on_retry(attempt, last)
        await sleep(delay)
    assert last is not None
    raise last
