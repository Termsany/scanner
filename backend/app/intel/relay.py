"""One-way hand-over relay: production research streams -> the research stack's own Redis (single-VPS design).

    python -m app.intel.relay        (compose service `research-relay`, profile "handoff"; off by default)

Production's scanner already hands research a bounded copy of what it holds (app.intel.bus.Publisher on the
production Redis, streams `<prefix>:capture`, `<prefix>:tap` and `<prefix>:trades`). This relay is the only research process that
touches production Redis, as an ACL user restricted to the research keys (`intel` today; a narrower `relay` user is
proposed in SINGLE_VPS_ARCHITECTURE.md). It:

* reads each stream with its own consumer group, re-reads its own pending entries first after a restart;
* copies the entry unchanged (envelope, producer epoch and sequence) into the research Redis, bounded by
  `INTEL_RELAY_MAX_BACKLOG_<STREAM>`; acknowledges in production only after the copy is stored (at least once;
  the worker's handlers are idempotent);
* when the research side is full it STOPS acknowledging: production's stream (bounded by its own
  INTEL_BUS_MAX_BACKLOG) then fills and the producer drops and counts. The sequence numbers carry every loss to the
  worker, which records it as a gap. Nothing is dropped silently, and nothing waits in the scanner;
* copies the publisher metrics key (hand-over latency, queue, drops) so the research guard sees them;
* never publishes into production streams, never reads other production keys (the ACL refuses them anyway).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
import time
from typing import Any

log = logging.getLogger("intel.relay")

RELAY_GROUP = "research-relay"
DEFAULT_MAX = {"capture": 200, "tap": 300, "trades": 200}


class Relay:
    def __init__(self, src: Any, dst: Any, *, prefix: str = "sirb:intel", streams: tuple[str, ...] = ("capture", "tap", "trades"),
                 max_backlog: dict[str, int] | None = None, consumer: str = "relay-1", batch: int = 20) -> None:
        self.src, self.dst = src, dst
        self.prefix = prefix
        self.streams = streams
        self.max = {**DEFAULT_MAX, **(max_backlog or {})}
        self.consumer = consumer
        self.batch = batch
        self.stats: dict[str, dict[str, int]] = {k: {"copied": 0, "held_full": 0, "errors": 0, "trimmed_lost": 0}
                                                 for k in streams}
        self.started: set[str] = set()
        self.last_ok: float | None = None

    def stream(self, kind: str) -> str:
        return f"{self.prefix}:{kind}"

    async def _start(self, kind: str) -> None:
        if kind not in self.started:
            await self.src.ensure_group(self.stream(kind), RELAY_GROUP)
            self.started.add(kind)

    async def once(self, kind: str, block_ms: int = 0) -> int:
        """Copy up to one batch of `kind`. Returns entries copied (0 when the research side is full)."""
        s = self.stream(kind)
        await self._start(kind)
        room = self.max.get(kind, 200) - await self.dst.xlen(s)
        if room <= 0:
            self.stats[kind]["held_full"] += 1
            return 0
        n = min(room, self.batch)
        entries = await self.src.read_pending(s, RELAY_GROUP, self.consumer, n)
        if not entries:
            entries = await self.src.read_new(s, RELAY_GROUP, self.consumer, n, block_ms=block_ms)
        lost = self.src.pop_trimmed(s) if hasattr(self.src, "pop_trimmed") else []
        if lost:
            # trimmed in production while pending here: the worker sees the sequence jump and records the gap
            self.stats[kind]["trimmed_lost"] += len(lost)
        done = []
        for mid, fields in entries:
            await self.dst.add(s, dict(fields))
            done.append(mid)
        if done:
            await self.src.ack(s, RELAY_GROUP, done)
            self.stats[kind]["copied"] += len(done)
        return len(done)

    async def copy_metrics(self) -> bool:
        raw = await self.src.get(f"{self.prefix}:publisher:metrics")
        if raw is None:
            return False
        await self.dst.set(f"{self.prefix}:publisher:metrics", raw, ttl_s=120)
        return True

    async def pass_once(self, block_ms: int = 0) -> int:
        n = 0
        for kind in self.streams:
            try:
                n += await self.once(kind, block_ms=block_ms if n == 0 else 0)
            except Exception:
                self.stats[kind]["errors"] += 1
                log.warning("relay %s failed", kind, exc_info=True)
        try:
            await self.copy_metrics()
            self.last_ok = time.time()
        except Exception:
            log.debug("publisher metrics copy failed", exc_info=True)
        await self.dst.set(f"{self.prefix}:relay:status",
                           json.dumps({"at": time.time(), "stats": self.stats}).encode(), ttl_s=60)
        return n


def _bus(url: str | None, username: str | None, password_file: str | None) -> Any:
    from app.config import redis_dsn
    from app.intel.bus import RedisBus

    dsn = redis_dsn(url, username, password_file)
    if not dsn:
        raise SystemExit("relay: a Redis URL is missing")
    return RedisBus(dsn)


async def _main() -> int:
    from app.intel.worker_env import check_env

    check_env()                                   # no trading secret in this process either
    e = os.environ
    src = _bus(e.get("RELAY_SOURCE_REDIS_URL"), e.get("RELAY_SOURCE_REDIS_USERNAME"),
               e.get("RELAY_SOURCE_REDIS_PASSWORD_FILE"))
    dst = _bus(e.get("REDIS_URL"), e.get("REDIS_USERNAME"), e.get("REDIS_PASSWORD_FILE"))
    relay = Relay(src, dst, prefix=e.get("INTEL_BUS_PREFIX", "sirb:intel"),
                  max_backlog={k: int(e[f"INTEL_RELAY_MAX_BACKLOG_{k.upper()}"]) for k in DEFAULT_MAX
                               if e.get(f"INTEL_RELAY_MAX_BACKLOG_{k.upper()}")})
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    while not stop.is_set():
        try:
            n = await relay.pass_once(block_ms=1000)
        except Exception:
            log.exception("relay pass failed")
            n = 0
        if n == 0:
            try:
                await asyncio.wait_for(stop.wait(), timeout=1.0)
            except TimeoutError:
                pass
    await src.close()
    await dst.close()
    return 0


def main() -> int:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    from app.intel.worker_env import SecretLeak

    try:
        return asyncio.run(_main())
    except SecretLeak as e:
        log.error("%s", e)
        return 78


if __name__ == "__main__":
    sys.exit(main())
