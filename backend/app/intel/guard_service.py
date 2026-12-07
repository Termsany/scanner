"""The research guard process: `python -m app.intel.guard_service` (compose service `research-guard`).

Every INTEL_GUARD_INTERVAL_S it collects
* host pressure and capacity from /proc and statvfs (app.intel.hostmetrics; no Docker socket, no capability);
* production telemetry from the read-only file the host exporter writes (deploy/research/prod_telemetry.py);
* research storage (app.intel.storage_guard), research stream depth and age, provider quota use (from the
  worker's status key),
runs app.intel.guard.Guard, and publishes the decision to the research Redis (`<prefix>:guard`, TTL three
intervals). The research worker obeys it and treats a missing or stale decision as PAUSE, so a dead guard stops
research instead of letting it run unwatched. Every level change is written to the research database
(`guard_transition` data-quality rows) and to the log; the current decision also goes to a health file.

Research only. The guard has no route to production's database or Redis and no way to change anything there.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
import time
from typing import Any

log = logging.getLogger("intel.guard")


class GuardService:
    def __init__(self, settings: Any, bus: Any, session_factory: Any, *, proc: str = "/proc",
                 cgroup: str = "/sys/fs/cgroup", clock=time.time) -> None:
        from app.intel.guard import Guard, GuardConfig
        from app.intel.hostmetrics import Deltas

        self.s = settings
        self.bus = bus
        self.sf = session_factory
        self.proc, self.cgroup = proc, cgroup
        self.clock = clock
        self.prefix = str(settings.intel_bus_prefix)
        self.guard = Guard(profile=str(settings.intel_research_profile), cfg=GuardConfig(
            cooldown_s=float(settings.intel_guard_cooldown_s), recover_samples=int(settings.intel_guard_recover_samples),
            stale_s=float(settings.intel_guard_stale_s)))
        self.deltas = Deltas()
        self.last: dict[str, Any] | None = None
        self.last_metrics: dict[str, Any] = {}
        self._ledger_at = 0.0
        self._active_since: dict[str, float] = {}   # stream -> when its workload became allowed

    async def research_metrics(self) -> tuple[dict[str, float | None], bool]:
        from app.intel import storage_guard

        m: dict[str, float | None] = {}
        ok = True
        try:
            async with asyncio.timeout(10):
                async with self.sf() as session:
                    st = await storage_guard.measure(session, float(self.s.intel_storage_budget_gb))
            m["research_storage_share"] = st.get("share")
            m["research_db_bytes"] = st.get("db_bytes")
            m["research_wal_bytes"] = st.get("wal_bytes")
        except Exception:
            log.debug("storage measurement failed", exc_info=True)
            m["research_storage_share"] = None
            ok = False
        # Backlog counts only streams the worker may drain at the current level. A stream whose workload is shed is
        # not read, so its age would only grow and hold the level that sheds it (PAUSE -> never recovers). Its age
        # counts from when its workload became allowed, so the worker gets the full thresholds to drain a backlog
        # that built up while it was shed. Shed depth is still reported (no rule), and the relay's MAXLEN bounds it.
        from app.intel.guard import STREAM_WORKLOAD, allowed

        depth, shed_depth, oldest = 0, 0, None
        try:
            now = self.clock()
            for kind, workload in STREAM_WORKLOAD.items():
                s = f"{self.prefix}:{kind}"
                n = int(await self.bus.xlen(s))
                if not allowed(workload, self.guard.profile, self.guard.level):
                    self._active_since.pop(kind, None)
                    shed_depth += n
                    continue
                since = self._active_since.setdefault(kind, now)
                depth += n
                o = await self.bus.oldest_ms(s)
                if o is not None:
                    age = now - max(o / 1000.0, since)
                    oldest = max(oldest or 0.0, age)
            m["research_queue_depth"] = float(depth)
            m["research_queue_oldest_s"] = round(oldest, 1) if oldest is not None else 0.0
            m["research_queue_shed_depth"] = float(shed_depth)
        except Exception:
            log.debug("queue measurement failed", exc_info=True)
            ok = False
        try:
            raw = await self.bus.get(f"{self.prefix}:worker:status")
            st = json.loads(raw) if raw else {}
            m["provider_quota_share"] = (st.get("providers") or {}).get("max_share")
            if st.get("at") is not None:
                m["research_worker_hb_age_s"] = round(self.clock() - float(st["at"]), 1)
        except Exception:
            log.debug("worker status unreadable", exc_info=True)
        return m, ok

    async def sample(self) -> dict[str, Any]:
        from app.intel.hostmetrics import derive_prod, host_metrics, read_prod_telemetry

        now = self.clock()
        host = host_metrics(self.proc, str(self.s.intel_guard_disk_path), self.cgroup)
        raw, prod_age = read_prod_telemetry(str(self.s.intel_guard_telemetry_file), now)
        prod = derive_prod(raw, self.deltas) if prod_age is not None else {}
        research, ok = await self.research_metrics()
        metrics = {**host, **prod, **research}
        ages = {"host": 0.0, "prod": prod_age, "research": 0.0 if ok else None}
        d = self.guard.step(metrics, now, ages)
        d["metrics"] = metrics
        d["ages"] = ages
        self.last, self.last_metrics = d, metrics
        return d

    async def post_decision(self, d: dict[str, Any]) -> None:
        ttl = float(self.s.intel_guard_interval_s) * 3
        await self.bus.set(f"{self.prefix}:guard", json.dumps(d, default=str).encode(), ttl_s=ttl)

    async def ledger(self, d: dict[str, Any]) -> None:
        """Level changes always; the current state at least every 10 minutes (so a long pause is visible)."""
        now = self.clock()
        if not d.get("changed") and now - self._ledger_at < 600:
            return
        self._ledger_at = now
        from app.intel.store import dq

        try:
            async with self.sf() as session:
                dq(session, "guard_transition" if d.get("changed") else "guard_state", provider="research_guard",
                   detail={k: d.get(k) for k in ("profile", "level", "from", "target", "reasons", "stale", "flapping",
                                                 "allowed", "cpu_scale", "transitions")})
                await session.commit()
        except Exception:
            log.debug("guard ledger write failed", exc_info=True)
        if d.get("changed"):
            log.warning("research guard: %s -> %s (%s)", d.get("from"), d.get("level"), "; ".join(d.get("reasons") or []))

    async def tick(self) -> dict[str, Any]:
        d = await self.sample()
        try:
            await self.post_decision(d)
        except Exception:
            log.warning("guard decision not published (research Redis unreachable); the worker fails safe",
                        exc_info=True)
        await self.ledger(d)
        try:
            from app.intel.worker import write_health_file

            write_health_file(str(self.s.intel_guard_health_file), {"at": d["at"], "level": d["level"]})
        except Exception:
            log.debug("guard health file failed", exc_info=True)
        return d


async def _main() -> int:
    from app.intel.worker import _isolate_settings

    s = _isolate_settings()
    from app.config import RedisCredentialsError
    from app.intel.bus import RedisBus
    from app.intel.db import research_sessionmaker

    try:
        dsn = s.redis_dsn()
    except RedisCredentialsError as e:
        log.error("guard refuses to start: %s", e)
        return 78
    if not dsn:
        log.error("guard needs REDIS_URL (the research Redis)")
        return 78
    bus = RedisBus(dsn)
    svc = GuardService(s, bus, research_sessionmaker(s), proc=os.environ.get("GUARD_PROC", "/proc"))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    log.info("research guard started (profile %s)", svc.guard.profile)
    first = True
    while not stop.is_set():
        try:
            # a tick that hangs must not leave a stale decision looking fresh: bounded, and the worker fails safe
            async with asyncio.timeout(max(30.0, float(s.intel_guard_interval_s) * 2)):
                d = await svc.tick()
            if first:
                log.info("research guard first decision: %s (%s)", d.get("level"), "; ".join(d.get("reasons") or []))
                first = False
        except TimeoutError:
            log.error("guard tick timed out; no decision published this round (the worker pauses when it is stale)")
        except Exception:
            log.exception("guard tick failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=float(s.intel_guard_interval_s))
        except TimeoutError:
            pass
    await bus.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Sirb research guard (research only)")
    p.add_argument("--health", action="store_true")
    a = p.parse_args(argv)
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    if a.health:
        from app.config import Settings

        s = Settings(_env_file=None)
        try:
            with open(str(s.intel_guard_health_file), encoding="utf-8") as f:
                at = float(json.load(f)["at"])
        except Exception as e:
            print(f"no guard health file ({type(e).__name__})")
            return 1
        age = time.time() - at
        print(f"guard decision {age:.0f}s ago")
        return 0 if age <= float(s.intel_guard_interval_s) * 3 + 5 else 1
    from app.intel.worker_env import SecretLeak

    try:
        return asyncio.run(_main())
    except SecretLeak as e:
        log.error("%s", e)
        return 78


if __name__ == "__main__":
    sys.exit(main())
