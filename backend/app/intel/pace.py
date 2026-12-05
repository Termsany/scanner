"""Cooperative scheduling for research work that shares the scanner's event loop.

Research runs in the scanner worker's asyncio loop. Pure-Python work between two awaits (ledgers, graphs, row
building) blocks that loop, so the scanner's next await resumes late. Two tools keep research low priority:

* `Pacer.tick()` inside loops: after `slice_ms` of work it yields (asyncio.sleep(0)), so no research stretch holds
  the loop for longer than about one slice; `Pacer.pause()` between batches sleeps `pause_ms`, letting queued
  scanner work run first.
* `offload(fn, ...)`: a self-contained CPU-heavy function (graph build, clustering, one wallet's ledger, capture
  row building) runs in a separate worker process (INTEL_OFFLOAD=process). A worker *thread* was measured first:
  it removed the long stalls but raised the scanner's p95, because the thread and the event loop then compete
  for the GIL (each scanner await could wait up to the 5 ms switch interval). A process has its own GIL.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, TypeVar

T = TypeVar("T")


class Pacer:
    def __init__(self, slice_ms: float = 4.0, pause_ms: float = 5.0) -> None:
        self.slice_s = max(0.0005, slice_ms / 1000.0)
        self.pause_s = max(0.0, pause_ms / 1000.0)
        self._t = time.perf_counter()
        self.yields = 0

    @classmethod
    def from_settings(cls, settings: Any) -> "Pacer":
        return cls(float(getattr(settings, "intel_yield_ms", 4.0)), float(getattr(settings, "intel_pause_ms", 5.0)))

    async def tick(self) -> None:
        if time.perf_counter() - self._t >= self.slice_s:
            self.yields += 1
            await asyncio.sleep(0)
            await _budget_wait()
            self._t = time.perf_counter()

    async def pause(self) -> None:
        self.yields += 1
        await asyncio.sleep(self.pause_s)
        await _budget_wait()
        self._t = time.perf_counter()


async def _budget_wait() -> None:
    """The research worker's CPU budget (app.intel.resources), if its profile set one. None in every other
    process, so the scanner's pacing is unchanged."""
    from app.intel.resources import budget

    b = budget()
    if b is not None:
        await b.wait()


_MODE = {"mode": "thread", "workers": 1}
_POOL: Any = None


def configure(settings: Any) -> None:
    """INTEL_OFFLOAD: process (default; CPU work runs in a separate process, so it never competes with the
    scanner's thread for the GIL), thread, or inline (debugging)."""
    _MODE["mode"] = str(getattr(settings, "intel_offload", "process"))
    _MODE["workers"] = max(1, int(getattr(settings, "intel_offload_workers", 1)))


def _pool() -> Any:
    global _POOL
    if _POOL is None:
        import multiprocessing
        from concurrent.futures import ProcessPoolExecutor

        _POOL = ProcessPoolExecutor(max_workers=_MODE["workers"], mp_context=multiprocessing.get_context("spawn"))
    return _POOL


async def offload(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run a self-contained pure function away from the event loop. Process mode needs a module-level function
    and picklable arguments; anything that cannot be pickled, or a broken pool, falls back to a thread."""
    mode = _MODE["mode"]
    if mode == "inline":
        return fn(*args, **kwargs)
    if mode == "process":
        import functools
        import pickle

        try:
            pickle.dumps((fn, args, kwargs))
        except Exception:
            mode = "thread"
        else:
            try:
                loop = asyncio.get_running_loop()
                return await loop.run_in_executor(_pool(), functools.partial(fn, *args, **kwargs))
            except Exception as e:      # BrokenProcessPool and the like: never lose the work
                from concurrent.futures.process import BrokenProcessPool

                if not isinstance(e, BrokenProcessPool):
                    raise
                _reset_pool()
                mode = "thread"
    return await asyncio.to_thread(fn, *args, **kwargs)


def _reset_pool() -> None:
    global _POOL
    if _POOL is not None:
        _POOL.shutdown(wait=False, cancel_futures=True)
    _POOL = None
