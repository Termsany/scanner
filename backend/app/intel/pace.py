"""Cooperative scheduling for research work that shares the scanner's event loop.

Research runs in the scanner worker's asyncio loop. Pure-Python work between two awaits (ledgers, graphs, row
building) blocks that loop, so the scanner's next await resumes late. Two tools keep research low priority:

* `Pacer.tick()` inside loops: after `slice_ms` of work it yields (asyncio.sleep(0)), so no research stretch holds
  the loop for longer than about one slice; `Pacer.pause()` between batches sleeps `pause_ms`, letting queued
  scanner work run first.
* `offload(fn, ...)`: a self-contained CPU-heavy function (graph build, clustering, one wallet's ledger) runs in a
  worker thread. The GIL still serialises Python, but the interpreter hands it back to the loop thread every
  switch interval (5 ms), so the loop is never stalled for the whole computation.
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
            self._t = time.perf_counter()

    async def pause(self) -> None:
        self.yields += 1
        await asyncio.sleep(self.pause_s)
        self._t = time.perf_counter()


async def offload(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    return await asyncio.to_thread(fn, *args, **kwargs)
