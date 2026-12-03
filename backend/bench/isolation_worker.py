"""The research worker side of bench.isolation_bench (a separate OS process, like the intel-worker container).

Runs app.intel.worker.ResearchWorker against the given database and Redis prefix until `--expect` captures were
processed, optionally runs one Smart Money pass, writes its own measurements as JSON and exits.
`--crash-after K`: after K captures, take one more message without acknowledging it and die (os._exit).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--redis", required=True)
    ap.add_argument("--prefix", required=True)
    ap.add_argument("--expect", type=int, required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--sm", action="store_true")
    ap.add_argument("--crash-after", type=int, default=None)
    ap.add_argument("--ready-key", default=None)
    ap.add_argument("--profile", default="full")
    a = ap.parse_args()

    from app.config import Settings
    from app.intel.bus import GROUP, RedisBus
    from app.intel.db import research_sessionmaker
    from app.intel.worker import ResearchWorker
    from tests.intel_helpers import T0

    st = Settings(_env_file=None).model_copy(update={
        "database_url": a.db, "redis_url": a.redis, "intel_bus_prefix": a.prefix, "intel_capture_enabled": True,
        "intel_discovery_enabled": False, "intel_sm_enabled": True, "intel_offload": "inline",
        "intel_worker_health_file": os.path.join(os.path.dirname(a.out), "hb.json"),
        "intel_worker_profile": a.profile})
    from app.intel import resources

    st, res_report = resources.apply(st)          # the same call the real worker makes (app.intel.worker._main)
    bus = RedisBus(a.redis)
    sf = research_sessionmaker(st)
    w = ResearchWorker(st, bus, sf, consumer=f"bench-{os.getpid()}", jobs=[])
    c = w.consumers["capture"]
    await c.start()
    if a.ready_key:
        await bus.set(a.ready_key, b"1", ttl_s=600)
    t0 = None
    deadline = time.time() + 600
    while c.stats["processed"] < a.expect and time.time() < deadline:
        if a.crash_after is not None and c.stats["processed"] >= a.crash_after:
            await bus.read_new(c.stream, GROUP, w.consumer, 1)     # taken, never acknowledged
            os._exit(9)
        n = await c.poll(count=1, block_ms=200)
        if resources.budget() is not None:
            await resources.budget().wait()
        if n and t0 is None:
            t0 = time.perf_counter() - 0.0
    cap_s = (time.perf_counter() - t0) if t0 else None
    sm_s = None
    if a.sm:
        from app.intel.sm.engine import SmartMoneyEngine

        t = time.perf_counter()
        await SmartMoneyEngine(st, sf).run_once(T0 + timedelta(days=5))
        sm_s = time.perf_counter() - t
    from sqlalchemy import text

    async with sf() as s:
        cycles = int((await s.execute(text("select count(distinct cycle_id) from intel_candidate_observations"))
                      ).scalar())
    t = os.times()
    try:
        import resource

        rss = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
    except Exception:
        rss = None
    out = {"processed": c.stats["processed"], "recovered": c.stats["recovered"], "claimed": c.stats["claimed"],
           "captures_s": round(cap_s, 3) if cap_s else None,
           "throughput_captures_per_s": round(c.stats["processed"] / cap_s, 2) if cap_s else None,
           "sm_pass_s": round(sm_s, 3) if sm_s is not None else None, "cpu_s": round(t.user + t.system, 2),
           "rss_mb": rss, "cycles_in_db": cycles, "resources": res_report,
           "cpu_budget": resources.budget().snapshot() if resources.budget() else None}
    Path(a.out).write_text(json.dumps(out), encoding="utf-8")
    await bus.set(f"{a.prefix}:done", b"1", ttl_s=600)
    await bus.close()
    from app.intel.db import _ENGINES

    for e in _ENGINES.values():
        await e.dispose()


if __name__ == "__main__":
    asyncio.run(main())
