"""JupiterExecutor.sol_price(): an unset or zero SOL price is never served from the cache.

The cache is (monotonic time, USD per SOL), initially (0.0, 0.0). It used to count as fresh whenever
time.monotonic() was below SOL_PRICE_TTL, which happens on a host (or CI runner) booted less than a minute ago: a
price of 0 came back and a buy divided by zero. These tests pin the clock instead of depending on the host's uptime.
"""

from __future__ import annotations

import asyncio

import pytest

import app.live as live_mod
from app.live import SOL_MINT, SOL_PRICE_TTL, JupiterExecutor, SwapError


class _Fetch:
    """Stands in for JupiterExecutor._prices: records calls and sets the module cache like the real one."""

    def __init__(self, price: float | None, clock: list[float]) -> None:
        self.price, self.clock, self.calls = price, clock, 0

    async def _prices(self, mints):
        assert mints == [SOL_MINT]
        self.calls += 1
        if self.price:
            live_mod._sol_px = (self.clock[0], float(self.price))
        return {}


@pytest.fixture
def clock(monkeypatch):
    now = [5.0]                                 # a host booted 5 s ago: monotonic time below the 60 s TTL
    monkeypatch.setattr(live_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(live_mod, "_sol_px", (0.0, 0.0))
    return now


def _price(fake: _Fetch) -> float:
    return asyncio.run(JupiterExecutor.sol_price(fake))


def test_unset_cache_is_not_fresh_right_after_boot(clock):
    fake = _Fetch(150.0, clock)
    assert _price(fake) == 150.0
    assert fake.calls == 1                       # fetched, not the 0.0 placeholder


def test_zero_price_is_never_served_even_when_recent(clock, monkeypatch):
    monkeypatch.setattr(live_mod, "_sol_px", (clock[0] - 1.0, 0.0))     # "fresh" but zero
    fake = _Fetch(140.0, clock)
    assert _price(fake) == 140.0 and fake.calls == 1


def test_no_price_from_the_api_raises_instead_of_returning_zero(clock):
    with pytest.raises(SwapError, match="no SOL price"):
        _price(_Fetch(None, clock))


def test_a_real_price_is_cached_for_the_ttl_then_refreshed(clock):
    fake = _Fetch(150.0, clock)
    assert _price(fake) == 150.0
    clock[0] += SOL_PRICE_TTL - 1
    fake.price = 151.0
    assert _price(fake) == 150.0 and fake.calls == 1                    # still cached
    clock[0] += 2
    assert _price(fake) == 151.0 and fake.calls == 2                    # expired: fetched again
