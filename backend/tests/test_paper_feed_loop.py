"""A dropped PumpPortal feed must not leave another price loop behind (coin5, pair paper)."""

import asyncio

import pytest

import app.coin5 as coin5
import app.pair_curve as pair_curve
from app.config import Settings


class _Feed:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, _):
        pass


@pytest.mark.parametrize("make", [
    lambda: coin5.Coin5Paper(Settings(coin5_paper_enabled=True), sol_usd=200.0),
    lambda: next(v for v in vars(pair_curve).values() if isinstance(v, type) and hasattr(v, "run_forever"))(
        Settings(pair_paper_enabled=True)),
])
def test_one_price_loop_after_many_feed_drops(make, monkeypatch):
    import websockets

    async def go():
        b = make()
        running = peak = drops = fails = 0

        async def loop(_):
            nonlocal running, peak, fails
            running += 1
            peak = max(peak, running)
            try:
                if not fails:                       # an error in the loop itself: it must come back
                    fails += 1
                    raise RuntimeError("database away")
                await real_sleep(3600)
            finally:
                running -= 1

        async def read(_):
            nonlocal drops
            drops += 1
            await real_sleep(0.005)
            raise ConnectionError("feed dropped")

        async def nothing(*a, **k):
            return None

        b._loop, b._read, b.resume = loop, read, nothing
        for name in ("refresh_sol_usd", "seed_creators"):
            if hasattr(b, name):
                setattr(b, name, nothing)
        task = asyncio.create_task(b.run_forever())
        await real_sleep(0.4)
        assert drops >= 5 and peak == 1 and running == 1
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await real_sleep(0.01)
        assert running == 0

    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda s, *a: real_sleep(min(s, 0.002)))
    monkeypatch.setattr(websockets, "connect", lambda *a, **k: _Feed())
    asyncio.run(go())
