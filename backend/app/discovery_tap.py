"""A read-only tap on the streams the worker already has open (Phase 5, research).

The paper curve engine (PumpPortal new tokens / trades / migrations, Helius bonding-curve accounts) and the
graduation engine (PumpPortal migrations, the migration transaction) already receive early-discovery data. Instead
of opening more connections, they hand a copy of each message to this tap with `emit(...)`; the research ingestor
(app.intel.early) drains it in the background.

Guarantees for the producers (trading and paper code):
* `emit` never blocks, never raises and does nothing unless the worker installed a tap (INTEL_DISCOVERY_ENABLED).
* The tap is a bounded deque: when research falls behind, the oldest items are dropped and counted per source
  (`dropped`), never silently; the queue cannot grow without bound.
* Stream connects and disconnects are recorded (`connected`, `disconnected`) so research can report coverage gaps
  instead of treating a reconnect window as "nothing happened".
This module imports nothing from the app: producers stay independent of the research code.
"""

from __future__ import annotations

import itertools
import time
from collections import deque
from typing import Any

TAP: "Tap | None" = None


class Tap:
    def __init__(self, maxlen: int = 20_000) -> None:
        self.q: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self.emitted: dict[str, int] = {}
        self.dropped: dict[str, int] = {}
        self.seq = itertools.count(1)
        self.streams: list[dict[str, Any]] = []        # connect / disconnect marks, drained with the items

    def put(self, source: str, kind: str, data: dict[str, Any]) -> None:
        if len(self.q) == self.q.maxlen:
            old = self.q[0]
            self.dropped[old["source"]] = self.dropped.get(old["source"], 0) + 1
        self.emitted[source] = self.emitted.get(source, 0) + 1
        self.q.append({"seq": next(self.seq), "source": source, "kind": kind, "wall": time.time(),
                       "mono": time.monotonic(), "data": data})

    def mark(self, source: str, state: str, detail: str | None = None) -> None:
        if len(self.streams) < 10_000:
            self.streams.append({"source": source, "state": state, "wall": time.time(), "detail": detail})

    def drain(self, n: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        items = []
        while self.q and len(items) < n:
            items.append(self.q.popleft())
        marks, self.streams = self.streams, []
        return items, marks


def install(maxlen: int = 20_000) -> Tap:
    global TAP
    TAP = Tap(maxlen)
    return TAP


def emit(source: str, kind: str, **data: Any) -> None:
    t = TAP
    if t is None:
        return
    try:
        t.put(source, kind, data)
    except Exception:       # never let research break a feed
        pass


def connected(source: str) -> None:
    t = TAP
    if t is not None:
        try:
            t.mark(source, "connected")
        except Exception:
            pass


def disconnected(source: str, detail: str | None = None) -> None:
    t = TAP
    if t is not None:
        try:
            t.mark(source, "disconnected", (detail or "")[:200])
        except Exception:
            pass
