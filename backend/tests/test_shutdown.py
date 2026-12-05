"""Graceful worker stop (app/shutdown.py): SIGTERM stops new trades, waits for one in flight, then cancels so the
`finally` blocks (lease hand-back, closing clients) run, all within a bounded time."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from app import shutdown
from app.live import JupiterExecutor, SwapError


@pytest.fixture(autouse=True)
def _clean():
    shutdown.reset()
    yield
    shutdown.reset()


def test_trade_methods_are_guarded():
    from app.eth_trader import EthSignalTrader

    for fn in (JupiterExecutor.buy, JupiterExecutor.sell, EthSignalTrader.buy, EthSignalTrader.sell):
        assert getattr(fn, "__shutdown_guarded__", False), fn


def test_no_new_trade_once_stopping():
    class X:
        pass

    async def go():
        shutdown.begin("test")
        with pytest.raises(SwapError, match="stopping"):
            await JupiterExecutor.buy(X(), "Mint", 10.0)          # refused before anything is built or signed
        with pytest.raises(SwapError, match="stopping"):
            await JupiterExecutor.sell(X(), "Mint", 1)
        from app.eth_trader import EthSignalTrader

        assert await EthSignalTrader.buy(X(), None, None, None) is False
        assert await EthSignalTrader.sell(X(), None, None, {}, "x") is None
    asyncio.run(go())
    assert shutdown.in_flight() == []


async def _supervise_with_manual_stop(main, grace, cleanup, stop_after):
    """supervise() with a stop triggered from inside (portable: no real signal on Windows)."""
    async def wrapped():
        return await main()

    # the steps supervise() takes after a stop signal (no real signal: portable)
    task = asyncio.ensure_future(wrapped())
    await asyncio.sleep(stop_after)
    shutdown.begin("test")
    t0 = time.monotonic()
    idle = await shutdown.wait_idle(grace)
    task.cancel()
    try:
        await asyncio.wait_for(asyncio.shield(shutdown._settle(task)), timeout=cleanup)
        timed_out = False
    except asyncio.TimeoutError:
        timed_out = True
    return idle, timed_out, time.monotonic() - t0


def test_in_flight_trade_finishes_then_cleanup_runs():
    log: list[str] = []

    async def main():
        async def a_trade():
            async with shutdown.trade("buy X"):
                await asyncio.sleep(0.5)
                log.append("trade recorded")

        async def loop():
            try:
                while True:
                    await asyncio.sleep(0.05)
            finally:
                log.append("lease released")
        await asyncio.gather(a_trade(), loop())

    idle, timed_out, took = asyncio.run(_supervise_with_manual_stop(main, grace=5, cleanup=2, stop_after=0.1))
    assert idle and not timed_out
    assert log == ["trade recorded", "lease released"]           # the trade finished before the cancel
    assert took < 2


def test_idle_stop_is_quick():
    log: list[str] = []

    async def main():
        try:
            await asyncio.sleep(3600)
        finally:
            log.append("closed")

    idle, timed_out, took = asyncio.run(_supervise_with_manual_stop(main, grace=5, cleanup=2, stop_after=0.05))
    assert idle and not timed_out and log == ["closed"] and took < 0.5


def test_stuck_trade_is_cancelled_after_the_grace():
    async def main():
        async with shutdown.trade("stuck sell"):
            await asyncio.sleep(3600)

    idle, timed_out, took = asyncio.run(_supervise_with_manual_stop(main, grace=0.3, cleanup=1, stop_after=0.05))
    assert idle is False and not timed_out and 0.3 <= took < 1.5


def test_hung_cleanup_is_bounded():
    async def main():
        try:
            await asyncio.sleep(3600)
        finally:
            await asyncio.shield(asyncio.sleep(3600))      # a close that never returns

    idle, timed_out, took = asyncio.run(_supervise_with_manual_stop(main, grace=1, cleanup=0.3, stop_after=0.05))
    assert timed_out and took < 1.0


def test_main_ending_on_its_own_returns_its_status():
    async def ok():
        return None

    async def bad():
        raise RuntimeError("boom")

    assert asyncio.run(shutdown.supervise(ok, 1, 1, signals=())) == 0
    assert asyncio.run(shutdown.supervise(bad, 1, 1, signals=())) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_real_sigterm_stops_a_process_cleanly_and_in_time(tmp_path: Path):
    """The production case: SIGTERM to a process running supervise(). Before the fix it was ignored (PID 1)."""
    script = tmp_path / "w.py"
    script.write_text(textwrap.dedent("""
        import asyncio, sys
        from app import shutdown

        async def main():
            async def a_trade():
                async with shutdown.trade("buy X"):
                    await asyncio.sleep(1.0)
                    print("trade recorded", flush=True)
            async def loop():
                try:
                    while True:
                        await asyncio.sleep(0.05)
                finally:
                    print("lease released", flush=True)
            print("ready", flush=True)
            await asyncio.gather(a_trade(), loop())

        sys.exit(shutdown.run(main, grace=5, cleanup=2))
    """))
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    p = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True, env=env)
    assert p.stdout.readline().strip() == "ready"
    t0 = time.monotonic()
    p.send_signal(signal.SIGTERM)
    out, _ = p.communicate(timeout=10)
    assert p.returncode == 0
    assert out.split() == ["trade", "recorded", "lease", "released"]
    assert time.monotonic() - t0 < 3


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_real_sigterm_to_supervise_triggers_the_stop_flag():
    async def go():
        seen = {}

        async def main():
            await asyncio.sleep(0.05)
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(3600)

        code = await shutdown.supervise(main, 1, 1)
        seen["stopping"] = shutdown.stopping()
        return code, seen
    code, seen = asyncio.run(go())
    assert code == 0 and seen["stopping"] is True


def test_compose_grace_covers_the_internal_budget():
    import yaml

    from app.config import Settings

    root = Path(__file__).resolve().parents[2]
    w = yaml.safe_load((root / "docker-compose.yml").read_text(encoding="utf-8"))["services"]["worker"]
    grace = int(str(w["stop_grace_period"]).rstrip("s"))
    s = Settings(_env_file=None)
    assert grace >= s.worker_stop_grace_seconds + s.worker_stop_cleanup_seconds + 5


# ---- a trade refused while stopping is not a failed trade (no sell_failed, no failed row, no alert) -------------
def _refusing_exec():
    from app.live import StopRefused
    from tests.test_live import FakeExec

    class Stopping(FakeExec):
        stopping = False

        async def buy(self, *a, **k):
            if self.stopping:
                raise StopRefused("worker is stopping: buy not started")
            return await super().buy(*a, **k)

        async def sell(self, *a, **k):
            if self.stopping:
                raise StopRefused("worker is stopping: sell not started")
            return await super().sell(*a, **k)
    return Stopping()


def _engine_run(x, steps):
    from sqlalchemy import select

    from app.live import CopyEngine
    from app.models import LivePosition
    from tests.test_live import _db, _s

    notes: list[str] = []

    async def note(text):
        notes.append(text)

    async def body(sess):
        eng = CopyEngine(x, _s(), notify=note)
        await eng.step(sess)
        for batch in steps:
            if callable(batch):
                await batch(sess)
                continue
            sess.add_all(batch)
            await sess.commit()
            await eng.step(sess)
        return (await sess.execute(select(LivePosition).order_by(LivePosition.id))).scalars().all()
    return _db(body), notes


def test_sell_refused_while_stopping_is_not_a_failed_sell():
    from tests.test_live import _trade

    x = _refusing_exec()

    async def stop(sess):
        x.stopping = True
    pos, notes = _engine_run(x, [[_trade()], stop, [_trade(side="sell", pct_sold=100, remaining=0)]])
    p = pos[0]
    assert p.status == "open" and int(p.tokens_raw) > 0
    assert not any(f.get("side") == "sell_failed" for f in p.fills or [])
    assert p.error is None and not any("failed" in n.lower() for n in notes)


def test_manual_sell_refused_while_stopping_is_kept_for_the_next_worker():
    from sqlalchemy import select

    from app.models import LivePosition
    from tests.test_live import _trade

    x = _refusing_exec()

    async def ask_and_stop(sess):
        p = (await sess.execute(select(LivePosition))).scalars().one()
        p.manual_sell_frac = 0.5
        await sess.commit()
        x.stopping = True
    pos, notes = _engine_run(x, [[_trade()], ask_and_stop, []])
    p = pos[0]
    assert p.manual_sell_frac == 0.5 and int(p.tokens_raw) > 0
    assert not any(f.get("side") == "sell_failed" for f in p.fills or [])


def test_buy_refused_while_stopping_leaves_no_failed_row_and_no_alert():
    from tests.test_live import _trade

    x = _refusing_exec()
    x.stopping = True
    pos, notes = _engine_run(x, [[_trade()]])
    assert pos == [] and not any("failed" in n.lower() for n in notes)


def test_a_cancelled_main_is_a_failure_code_not_a_crash():
    async def main():
        raise asyncio.CancelledError

    assert asyncio.run(shutdown.supervise(main, 1, 1, signals=())) == 1
