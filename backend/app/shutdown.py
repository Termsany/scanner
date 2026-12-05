"""Graceful stop of the worker (SIGTERM from `docker compose stop` / a redeploy).

Why this exists: the worker is PID 1 in its container. Linux gives PID 1 no default action for SIGTERM, and
asyncio.run() installs no handler for it, so the signal was ignored: `docker compose stop -t 60 worker` waited the
full 60 s and then killed it (2026-12-04, exit 137). A kill can land in the middle of a swap (sent, not yet
recorded), and the trading lease is never handed back, so the next worker waits for it to expire.

What a stop does now:
  1. SIGTERM / SIGINT set the stop flag: no new trade starts (buys and sells are refused before anything is
     built or sent; the next worker picks the work up from the database);
  2. trades already in flight get up to `grace` seconds to finish and be recorded;
  3. then every task is cancelled, so the normal `finally` blocks run: the live trader hands its lease back, HTTP
     clients and the database pool close;
  4. if that cleanup hangs past `cleanup` seconds the process exits anyway (the lease then expires on its own).

Nothing here touches the cursors: each copied trade is committed one at a time (a restart never repeats a swap
that was recorded), and the lease keeps two workers from trading at once.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
import signal
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

log = logging.getLogger("shutdown")

_stopping = False
_inflight: dict[int, str] = {}      # id -> what is running (for the log)
_next_id = 0


class ShuttingDown(Exception):
    """A trade asked to start while the worker is stopping."""


def stopping() -> bool:
    return _stopping


def begin(reason: str = "stop requested") -> None:
    global _stopping
    if not _stopping:
        _stopping = True
        log.warning("worker stopping (%s): no new trades; %d in flight", reason, len(_inflight))


def reset() -> None:
    """Tests only."""
    global _stopping, _next_id
    _stopping, _next_id = False, 0
    _inflight.clear()


def in_flight() -> list[str]:
    return list(_inflight.values())


@asynccontextmanager
async def trade(what: str):
    """Marks one trade as in flight. Refused (ShuttingDown) once a stop has begun; one that already started is
    waited for by `run`."""
    global _next_id
    if _stopping:
        raise ShuttingDown(f"worker is stopping: {what} not started")
    _next_id += 1
    key = _next_id
    _inflight[key] = what
    try:
        yield
    finally:
        _inflight.pop(key, None)


def guarded(what: str, refused: Callable[[ShuttingDown], Any] | None = None):
    """Decorator for an async trade method: refuse it once stopping, track it while it runs. `refused` turns the
    refusal into the method's own error or return value (None: raise ShuttingDown)."""
    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            try:
                ctx = trade(what)
                await ctx.__aenter__()
            except ShuttingDown as exc:
                if refused is None:
                    raise
                return refused(exc)
            try:
                return await fn(*args, **kwargs)
            finally:
                await ctx.__aexit__(None, None, None)
        wrapper.__shutdown_guarded__ = True
        return wrapper
    return deco


async def wait_idle(timeout: float) -> bool:
    """True once nothing is in flight; False when `timeout` ran out first."""
    deadline = time.monotonic() + timeout
    while _inflight:
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.1)
    return True


async def supervise(main: Callable[[], Awaitable[Any]], grace: float, cleanup: float,
                    signals: tuple[int, ...] = (signal.SIGTERM, signal.SIGINT)) -> int:
    """Run `main` until it ends or a stop signal arrives; then stop as described above. Returns an exit code."""
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in signals:
        try:
            loop.add_signal_handler(sig, lambda s=sig: (begin(signal.Signals(s).name), stop.set()))
        except (NotImplementedError, RuntimeError, ValueError):     # Windows: Ctrl+C still raises KeyboardInterrupt
            pass
    task = asyncio.ensure_future(main())
    waiter = asyncio.ensure_future(stop.wait())
    try:
        done, _ = await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            return 1 if task.cancelled() or task.exception() is not None else 0
        t0 = time.monotonic()
        if not await wait_idle(grace):
            log.error("worker stopping: still in flight after %.0fs, cancelling: %s", grace, ", ".join(in_flight()))
        else:
            log.info("worker stopping: nothing in flight (%.1fs)", time.monotonic() - t0)
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(_settle(task)), timeout=cleanup)
        except asyncio.TimeoutError:
            log.error("worker stopping: cleanup still running after %.0fs, exiting anyway", cleanup)
            return 2
        log.info("worker stopped cleanly in %.1fs", time.monotonic() - t0)
        return 0
    finally:
        waiter.cancel()
        for sig in signals:
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass


async def _settle(task: asyncio.Future) -> None:
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        log.exception("worker stopping: a task failed while it was cancelled")


def run(main: Callable[[], Awaitable[Any]], grace: float, cleanup: float) -> int:
    code = asyncio.run(supervise(main, grace, cleanup))
    if code == 2:
        os._exit(2)                     # a hung cleanup must not keep the container from stopping
    return code
