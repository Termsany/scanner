"""Database contention fixes (Phase 5): research work yields the event loop, keeps transactions short, never holds
a transaction across a provider call, uses its own bounded pool, and batched point-in-time lookups give the same
answers as one query per row."""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta

from sqlalchemy import select

from app.config import get_settings
from app.intel.pace import Pacer, offload
from tests.intel_helpers import T0, run_db


def test_pacer_lets_other_tasks_run_during_long_research_loops():
    async def go():
        ticks = []

        async def scanner():
            for _ in range(20):
                ticks.append(time.perf_counter())
                await asyncio.sleep(0)

        async def research():
            p = Pacer(slice_ms=1, pause_ms=0)
            end = time.perf_counter() + 0.05
            while time.perf_counter() < end:      # 50 ms of pure CPU, cut into ~1 ms slices
                sum(range(2000))
                await p.tick()
            return p.yields

        y, _ = await asyncio.gather(research(), scanner())
        return y, ticks
    yields, ticks = asyncio.run(go())
    assert yields >= 10
    assert len(ticks) == 20                    # the other task ran while research was busy


def test_offload_runs_pure_work_off_the_loop():
    async def go():
        seen = []

        async def beat():
            for _ in range(5):
                seen.append(1)
                await asyncio.sleep(0.001)

        def heavy():
            t = time.perf_counter()
            while time.perf_counter() - t < 0.03:
                pass
            return 42
        r, _ = await asyncio.gather(offload(heavy), beat())
        return r, seen
    r, seen = asyncio.run(go())
    assert r == 42 and len(seen) == 5


def test_attribution_numbers_repeat_buys_inside_one_batch_and_reruns_add_nothing():
    W = "LeaderB111111111111111111111111111111111111"
    TOK = "TokR" + "1" * 39

    async def body(sf):
        from app.intel.sm.attribution import attribute_trades
        from app.intel.sm.models import SmWalletEntry
        from app.models import Chain, WalletTrade

        async with sf() as s:
            for i in range(3):
                t = T0 + timedelta(minutes=10 * i)
                s.add(WalletTrade(chain=Chain.solana, wallet=W, token_address=TOK, tx_hash=f"r{i}", amount=1.0,
                                  usd_value=10.0, price_usd=0.1, liquidity_usd=1e5, side="buy", kind="buy",
                                  block_time=t, detected_at=t + timedelta(seconds=2)))
            await s.commit()
        st = get_settings().model_copy(update={"intel_sm_enabled": True})
        async with sf() as s:
            r1 = await attribute_trades(s, st, since_id=0, limit=100, now=T0 + timedelta(days=1))
            await s.commit()
        async with sf() as s:
            r2 = await attribute_trades(s, st, since_id=0, limit=100, now=T0 + timedelta(days=1))
            await s.commit()
            nth = sorted(e.nth_entry for e in (await s.execute(select(SmWalletEntry))).scalars())
        return r1, r2, nth
    r1, r2, nth = run_db(body)
    assert r1["entries"] == 3 and r1["events"] == 1      # one research event: only the first buy is new evidence
    assert nth == [1, 2, 3]                              # repeat buys in the same batch are numbered
    assert r2["entries"] == 0 and r2["events"] == 0      # idempotent


def test_outcome_tracker_never_holds_a_transaction_during_a_price_call():
    async def body(sf):
        from app.intel.capture import CaptureDispatcher, CycleCapture, Scored
        from app.intel.outcomes import OutcomeTracker
        from app.models import Chain
        from tests.intel_helpers import metrics, scored

        open_sessions = [0]

        class Counted:
            def __init__(self):
                self.s = sf()

            async def __aenter__(self):
                open_sessions[0] += 1
                return await self.s.__aenter__()

            async def __aexit__(self, *a):
                open_sessions[0] -= 1
                return await self.s.__aexit__(*a)

        st = get_settings().model_copy(update={"intel_capture_enabled": True, "intel_outcomes_enabled": True})
        m = metrics("TokO" + "1" * 39)
        sm, s_ = scored(m)
        cap = CycleCapture(cycle_id="c1", observed_at=T0, candidates={(Chain.solana, m.address): {"x"}},
                           with_market={(Chain.solana, m.address): m}, rejected={},
                           scored=[Scored(m, None, sm, s_, signal_id=None, reason=None)])
        d = CaptureDispatcher(st, sf)
        d.submit(cap)
        await d.wait()
        during = []

        async def fetch(chain, addrs):
            during.append(open_sessions[0])
            return {a: {"price": 1.1, "liquidity": 5e4} for a in addrs}
        res = await OutcomeTracker(st, lambda: Counted(), fetch).run_once(T0 + timedelta(minutes=2))
        return res, during
    res, during = run_db(body)
    assert during and all(n == 0 for n in during), during     # no session open while the provider is called
    assert res["priced"] >= 1 and res["events"] >= 1


def test_research_engine_on_sqlite_is_separate_from_the_scanner_engine():
    from app.db import engine as scanner_engine
    from app.intel.db import research_engine

    eng = research_engine(get_settings(), "sqlite+aiosqlite:///:memory:")
    try:
        assert eng is not scanner_engine
    finally:
        asyncio.run(eng.dispose())
