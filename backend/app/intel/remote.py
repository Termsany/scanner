"""Scanner-process side of research isolation (INTEL_WORKER_MODE=remote, Phase 7).

The scanner worker keeps only two research duties, both bounded and non-blocking:
* hand each cycle's capture to the research bus (RemoteCapture.submit: a deque append);
* forward the discovery tap (the read-only copy of the curve / graduation feeds) to the bus every
  INTEL_BUS_TAP_SECONDS, in batches of INTEL_BUS_TAP_BATCH items.

Everything else (writes, queries, outcome pricing, Smart Money, early discovery, Alpha V2) runs in the research
worker process. With every research flag off nothing here starts.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

log = logging.getLogger("intel.remote")


class TapForwarder:
    def __init__(self, tap: Any, publisher: Any, settings: Any) -> None:
        self.tap = tap
        self.pub = publisher
        self.s = settings
        self._dropped_sent: dict[str, int] = {}
        self._emitted_sent: dict[str, int] = {}
        self.batches = 0

    def _delta(self, now: dict[str, int], sent: dict[str, int]) -> dict[str, int]:
        out = {}
        for k, v in now.items():
            d = v - sent.get(k, 0)
            if d:
                out[k] = d
            sent[k] = v
        return out

    def forward_once(self) -> int:
        """Drain up to a few batches into the publisher's queue. Pure memory work, no I/O."""
        n = 0
        batch = max(1, int(self.s.intel_bus_tap_batch))
        for _ in range(8):
            items, marks = self.tap.drain(batch)
            dropped = self._delta(dict(self.tap.dropped), self._dropped_sent)
            emitted = self._delta(dict(self.tap.emitted), self._emitted_sent)
            if not items and not marks and not dropped:
                break
            first = items[0]["seq"] if items else 0
            body = {"items": items, "marks": marks, "tap_dropped": dropped, "tap_emitted": emitted}
            self.pub.submit("tap", f"tap:{self.pub.epoch}:{first}:{len(items)}", lambda b=body: b)
            self.batches += 1
            n += len(items)
            if len(items) < batch:
                break
        return n

    async def run_forever(self) -> None:
        while True:
            try:
                self.forward_once()
            except Exception:
                log.exception("tap forward failed")
            await asyncio.sleep(float(self.s.intel_bus_tap_seconds))


def remote_enabled(settings: Any) -> bool:
    return str(getattr(settings, "intel_worker_mode", "remote")) == "remote"


def research_wanted(settings: Any) -> bool:
    return bool(settings.intel_capture_enabled or settings.intel_discovery_enabled)


def make_publisher(settings: Any, bus: Any = None) -> Any | None:
    """None when no research hand-over is needed or no Redis is configured (then research capture is off and
    the reason is logged: the scanner never falls back to running research on its own loop)."""
    from app.intel.bus import Publisher, bus_from_settings

    if not research_wanted(settings):
        return None
    if bus is None:
        from app.config import RedisCredentialsError

        try:
            bus = bus_from_settings(settings)
        except RedisCredentialsError as e:
            log.error("research hand-over is off: Redis credentials unusable (%s); the scanner is unaffected", e)
            return None
    if bus is None:
        log.warning("INTEL_WORKER_MODE=remote needs REDIS_URL; research hand-over is off (scanner unaffected)")
        return None
    return Publisher(bus, settings)
