"""The research worker process (Phase 7): `python -m app.intel.worker`, compose service `intel-worker`.

Everything research does runs here, on this process's own event loop and its own database pool, never on the
scanner / live-trader loop:

* consuming the scanner's hand-overs from Redis Streams (app.intel.bus): cycle captures, discovery-tap batches;
* outcome evaluation (INTEL_OUTCOMES_ENABLED), Smart Money V2 with clustering (INTEL_SM_ENABLED), early discovery
  and manipulation analysis (INTEL_EARLY_ENABLED), Entry Timing + Alpha Scoring V2 (INTEL_ALPHA_V2_ENABLED).
  Backtests stay on the admin CLI / API and are bounded there.

Operational safety
* secret isolation: app.intel.worker_env refuses to start with trading / admin secrets in the environment and
  never reads backend/.env;
* health: a heartbeat every INTEL_WORKER_HEARTBEAT_S to Redis (`<prefix>:worker:hb:<consumer>`, TTL 3 beats), to a
  local file (the container health check: `python -m app.intel.worker --health`) and to intel_job_checkpoints;
* pause / resume: `<prefix>:control` = "paused" (set from the admin API) stops consuming and all engine passes;
  messages wait in the bounded streams; anything the producer then drops is counted and recorded as a gap;
* throttling: when the backlog is above INTEL_WORKER_THROTTLE_BACKLOG or a research DB ping is slower than
  INTEL_WORKER_THROTTLE_DB_MS, engine passes are skipped (consumption continues first) and every skip is recorded
  as a `research_throttled` data-quality row. Throttling never changes which candidates are sampled: hand-overs
  are consumed in full or their loss is recorded;
* graceful shutdown on SIGTERM / SIGINT: the current message finishes and is acknowledged, engines stop between
  passes, pools are closed. Unacknowledged messages are re-read on the next start;
* failure isolation: the scanner and live trader run in another container; this process dying changes nothing
  for them (their hand-over is a bounded queue append and a counted drop).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import socket
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

log = logging.getLogger("intel.worker")

EX_CONFIG = 78

# research workload of each stream and job (app.intel.guard.WORKLOADS); the guard's level decides which may run
from app.intel.guard import STREAM_WORKLOAD  # noqa: E402
JOB_WORKLOAD = {"outcomes": "outcomes", "daily": "maintenance", "smart_money": "smart_money", "early": "early",
                "alpha_v2": "alpha_v2"}


def _ts(v: Any) -> datetime | None:
    if v is None or isinstance(v, datetime):
        return v
    d = datetime.fromisoformat(str(v))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def trade_row(t: dict[str, Any]) -> Any:
    """A handed-over trade (remote.TRADE_FIELDS) as the row shape reconstruct.from_wallet_trade reads; None when a
    required field is missing (never filled in)."""
    from types import SimpleNamespace

    try:
        if not (t.get("wallet") and t.get("token_address") and t.get("tx_hash") and t.get("detected_at")):
            return None
        return SimpleNamespace(
            id=t.get("id"), chain=str(t.get("chain") or "solana"), wallet=str(t["wallet"]),
            token_address=str(t["token_address"]), tx_hash=str(t["tx_hash"]),
            amount=float(t["amount"]) if t.get("amount") is not None else None,
            usd_value=float(t["usd_value"]) if t.get("usd_value") is not None else None,
            side=t.get("side"), kind=t.get("kind"), block_time=_ts(t.get("block_time")),
            detected_at=_ts(t["detected_at"]), source=str(t.get("source") or "tracked"))
    except (TypeError, ValueError):
        return None


@dataclass
class Job:
    name: str
    enabled: Callable[[], bool]
    interval_s: float
    run: Callable[[], Awaitable[Any]]
    timeout_s: float = 600.0
    next_at: float = 0.0
    last: Any = None
    runs: int = 0
    skipped: int = 0
    failures: int = 0
    last_s: float | None = None


@dataclass
class Health:
    started_at: float = field(default_factory=time.time)
    beats: int = 0
    paused: bool = False
    throttled: str | None = None
    db_ping_ms: float | None = None
    backlog: dict[str, int] = field(default_factory=dict)       # every stream (status); see `shed`
    oldest_age_s: float | None = None          # oldest unprocessed entry the worker may drain now (None = not measured)
    shed: list[str] = field(default_factory=list)                 # streams the guard does not let it read right now
    publisher: dict[str, Any] | None = None    # the scanner's publisher metrics as last read ({"missing": True}: none)


def _rss_mb() -> float | None:
    try:
        import resource

        r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return round(r / 1024 if sys.platform != "darwin" else r / 1024 / 1024, 1)
    except Exception:
        return None


def _cpu_s() -> float:
    t = os.times()
    return round(t.user + t.system, 2)


class ResearchWorker:
    def __init__(self, settings: Any, bus: Any, session_factory: Any, *, consumer: str | None = None,
                 jobs: list[Job] | None = None, tap_ingestor: Any = None) -> None:
        from app.intel.bus import Consumer

        self.s = settings
        self.bus = bus
        self.sf = session_factory
        self.prefix = str(settings.intel_bus_prefix)
        self.consumer = consumer or f"{socket.gethostname()}-{os.getpid()}"
        self.stop_event = asyncio.Event()
        self.health = Health()
        self.jobs: list[Job] = jobs if jobs is not None else []
        self._tap_ingestor = tap_ingestor
        self._last_throttle_note = 0.0
        self._pub_hist: deque[tuple[str, float, int, int]] = deque(maxlen=8)   # (epoch, at, submitted, dropped)
        self._alert_at: dict[str, float] = {}
        self.gates: dict[str, Any] | None = None       # last app.intel.health.evaluate result
        self._gates_at = -1e9
        # single-VPS research stack: the research guard's decision (app.intel.guard), skips per workload
        self.guard: dict[str, Any] | None = None
        self._guard_at = -1e9
        self._allowed_since: dict[str, float] = {}    # stream -> when the guard last let this worker read it
        self.skips: dict[str, int] = {}
        self._skips_noted: dict[str, int] = {}
        self._skip_note_at = -1e9
        self.governors: list[Any] = []
        self._base_quota: float | None = None
        self.consumers = {
            "capture": Consumer(bus, settings, "capture", self.handle_capture, consumer=self.consumer,
                                on_gap=self.on_gap, load_cp=self.load_cp, save_cp=self.save_cp),
            "tap": Consumer(bus, settings, "tap", self.handle_tap, consumer=self.consumer,
                            on_gap=self.on_gap, load_cp=self.load_cp, save_cp=self.save_cp),
            "trades": Consumer(bus, settings, "trades", self.handle_trades, consumer=self.consumer,
                               on_gap=self.on_gap, load_cp=self.load_cp, save_cp=self.save_cp),
        }

    # ---- what each stream needs --------------------------------------------------------------------------------
    def wants(self, kind: str) -> bool:
        """Disabled research flags mean no consumption work at all (messages are not produced either)."""
        if kind == "capture":
            return bool(self.s.intel_capture_enabled)
        if kind == "tap":
            return bool(self.s.intel_discovery_enabled)
        if kind == "trades":
            return bool(self.s.intel_sm_enabled)
        return False

    async def handle_capture(self, m: Any) -> None:
        from app.intel.capture import capture_from_body, write_capture
        from app.intel.pace import configure

        configure(self.s)
        cap = capture_from_body(m.body)
        s = self.s
        async with asyncio.timeout(float(s.intel_capture_timeout_seconds) * 3):
            async with self.sf() as session:
                await write_capture(session, cap, research_min_score=s.intel_research_min_score,
                                    negative_rate=s.intel_negative_sample_rate, shadow=s.intel_shadow_enabled,
                                    cooldown_s=s.intel_research_cooldown_seconds,
                                    max_rows=s.intel_capture_max_per_cycle, full=bool(m.body.get("full", True)))
                await session.commit()

    def tap_ingestor(self) -> Any:
        if self._tap_ingestor is None:
            from app.discovery_tap import Tap
            from app.intel.early.ingest import Ingestor

            ing = Ingestor(self.s, Tap(maxlen=1))
            ing.started = True          # restart gaps come from the transport (sequence numbers), not the clock
            self._tap_ingestor = ing
        return self._tap_ingestor

    async def handle_tap(self, m: Any) -> None:
        ing = self.tap_ingestor()
        body = m.body or {}
        for src, d in (body.get("tap_dropped") or {}).items():       # per-message deltas from the scanner's tap
            if d:
                ing.tap.dropped[src] = ing.tap.dropped.get(src, 0) + int(d)
        async with self.sf() as session:
            await ing.ingest_items(session, list(body.get("items") or []), list(body.get("marks") or []))
            from app.intel.store import heartbeat

            await heartbeat(session, "early:ingest", last_drain_at=datetime.now(timezone.utc).isoformat(),
                            transport="bus", emitted=body.get("tap_emitted"))
            await session.commit()

    async def handle_trades(self, m: Any) -> None:
        """V1 tracker trades handed over by the scanner (remote.TradeForwarder) -> Smart Money V2 movements.
        Writes only research tables (sm_wallets / sm_wallet_txs); never the tracker's own wallet_trades table."""
        from app.intel.sm.engine import import_trade_rows

        body = m.body or {}
        rows = [r for r in (trade_row(t) for t in (body.get("trades") or [])) if r is not None]
        sources = {(r.chain, r.wallet): r.source for r in rows}
        async with self.sf() as session:
            n = await import_trade_rows(session, rows, sources, datetime.now(timezone.utc)) if rows else 0
            from app.intel.store import heartbeat

            await heartbeat(session, "sm:handover", last_id=body.get("last_id"), trades=len(rows), movements=n,
                            excluded_own=body.get("excluded_own"))
            await session.commit()

    async def on_gap(self, kind: str, detail: dict[str, Any]) -> None:
        from app.intel.store import dq, insert_ignore

        n = int(detail.get("messages") or 1)
        async with self.sf() as session:
            dq(session, kind[:24], provider="research_bus", count=n, detail=detail)
            if detail.get("stream") == "tap" and kind in ("transport_gap", "producer_dropped", "dead_letter"):
                from app.intel.early.ingest import TAP_SOURCES
                from app.intel.early.models import EdStreamGap

                now = datetime.now(timezone.utc)
                since = detail.get("since")
                until = detail.get("until")
                a = datetime.fromtimestamp(float(since), tz=timezone.utc) if since else now
                b = datetime.fromtimestamp(float(until), tz=timezone.utc) if until else now
                await insert_ignore(session, EdStreamGap, [
                    {"source": s, "started_at": a, "ended_at": b, "reason": kind[:32],
                     "detail": {**detail, "note": "tap items lost between scanner and research worker"}}
                    for s in TAP_SOURCES], ["source", "started_at"])
            await session.commit()

    async def load_cp(self, kind: str) -> Any:
        from app.intel.bus import Checkpoint
        from app.intel.store import checkpoint

        async with self.sf() as session:
            cp = await checkpoint(session, f"worker:bus:{kind}")
            st = cp.state or {}
            await session.commit()
        return Checkpoint(epoch=st.get("epoch", ""), seq=int(st.get("seq") or 0),
                          produced_at=float(st.get("produced_at") or 0), last_id=st.get("last_id", ""))

    async def save_cp(self, kind: str, cp: Any) -> None:
        from app.intel.store import checkpoint

        async with self.sf() as session:
            row = await checkpoint(session, f"worker:bus:{kind}")
            row.state = {"epoch": cp.epoch, "seq": cp.seq, "produced_at": cp.produced_at, "last_id": cp.last_id}
            row.cursor = cp.last_id
            row.heartbeat_at = datetime.now(timezone.utc)
            row.status = "running"
            await session.commit()

    # ---- control, health, throttling ---------------------------------------------------------------------------
    async def paused(self) -> bool:
        try:
            v = await self.bus.get(f"{self.prefix}:control")
        except Exception:
            v = b"paused" if self.guard_required() else None    # research Redis down: fail safe in the stack
            if v is None:
                return self.health.paused
        self.health.paused = (v or b"").decode() == "paused"
        if not self.health.paused and self.guard_required():
            g = await self.guard_view()
            self.health.paused = g.get("level_n") == 3
        return self.health.paused

    # ---- single-VPS guard ---------------------------------------------------------------------------------------
    def guard_required(self) -> bool:
        return bool(getattr(self.s, "intel_guard_required", False))

    async def guard_view(self) -> dict[str, Any]:
        """The guard's decision as this worker applies it (app.intel.guard.worker_view): missing, unreadable or
        stale means PAUSE. Read at most once a second."""
        from app.intel.guard import worker_view

        if self.guard is not None and time.monotonic() - self._guard_at < 1.0:
            return self.guard
        self._guard_at = time.monotonic()
        raw = None
        try:
            raw = await self.bus.get(f"{self.prefix}:guard")
            d = json.loads(raw) if raw else None
        except Exception:
            d = None
        self.guard = worker_view(d, time.time(), float(getattr(self.s, "intel_guard_stale_s", 60.0)))
        self._scale_cpu(float(self.guard.get("cpu_scale") or 0.0))
        return self.guard

    def _scale_cpu(self, scale: float) -> None:
        b = _budget()
        if b is None:
            return
        if self._base_quota is None:
            self._base_quota = b.quota
        b.quota = max(0.05, self._base_quota * scale) if scale > 0 else max(0.05, self._base_quota * 0.25)

    async def workload_allowed(self, workload: str) -> bool:
        if not self.guard_required():
            return True
        g = await self.guard_view()
        return workload in (g.get("allowed") or [])

    def note_skip(self, workload: str, n: int = 1) -> None:
        self.skips[workload] = self.skips.get(workload, 0) + n

    async def flush_skips(self, force: bool = False) -> dict[str, int] | None:
        """Every skip is counted; the counts since the last note are written once a minute (`research_skipped`)."""
        if not force and time.monotonic() - self._skip_note_at < 60:
            return None
        new = {k: v - self._skips_noted.get(k, 0) for k, v in self.skips.items() if v - self._skips_noted.get(k, 0)}
        if not new:
            return None
        from app.intel.store import dq

        try:
            async with self.sf() as session:
                dq(session, "research_skipped", provider="research_worker", count=sum(new.values()),
                   detail={"skipped": new, "guard_level": (self.guard or {}).get("level"),
                           "reasons": (self.guard or {}).get("reasons"),
                           "note": "postponed by the research guard; stream entries wait (bounded) or are "
                                   "recorded as gaps; nothing is dropped silently"})
                await session.commit()
        except Exception:
            log.debug("could not record skips", exc_info=True)
            return None
        self._skip_note_at = time.monotonic()
        self._skips_noted = dict(self.skips)
        return new

    async def db_ping_ms(self) -> float | None:
        from sqlalchemy import text

        t = time.perf_counter()
        try:
            async with asyncio.timeout(5):
                async with self.sf() as session:
                    await session.execute(text("SELECT 1"))
        except Exception:
            return None
        return round((time.perf_counter() - t) * 1000, 2)

    async def backlog(self) -> dict[str, int]:
        """Depth of every stream; the age (and the throttle's depth) only of streams this worker may drain now.

        A stream whose workload the guard sheds is not read, so its age only grows: counted, it tripped the
        queue-age health gate and throttled the passes that ARE allowed (2026-12-07: `outcomes`, the only price
        poller, skipped for 68 minutes while the tap waited at SHED). The age of a stream counts from when it became
        allowed, so a backlog built while shed gets the full gate thresholds to drain. Shed streams are bounded by
        the relay's MAXLEN and listed in `shed`."""
        out: dict[str, int] = {}
        ages: list[float] = []
        shed: list[str] = []
        now = time.time()
        for k, c in self.consumers.items():
            try:
                out[k] = await c.backlog()
                if not await self.workload_allowed(STREAM_WORKLOAD.get(k, k)):
                    self._allowed_since.pop(k, None)
                    shed.append(k)
                    continue
                since = self._allowed_since.setdefault(k, now)
                ages.append(min(await c.oldest_age_s(), now - since))
            except Exception:
                out[k] = -1
        self.health.shed = shed
        measured = len(out) - len(shed)
        self.health.oldest_age_s = round(max(ages), 1) if len(ages) == measured and ages else (
            0.0 if measured == 0 and -1 not in out.values() else None)
        return out

    def active_backlog(self) -> dict[str, int]:
        """The streams of `health.backlog` this worker may drain now (what the throttle and health gates judge)."""
        return {k: v for k, v in self.health.backlog.items() if k not in self.health.shed}

    async def throttle_reason(self) -> str | None:
        self.health.backlog = await self.backlog()
        self.health.db_ping_ms = await self.db_ping_ms()
        total = sum(v for v in self.active_backlog().values() if v > 0)
        if total > int(self.s.intel_worker_throttle_backlog):
            return f"backlog {total} > {self.s.intel_worker_throttle_backlog}"
        if self.health.db_ping_ms is None:
            return "research database unreachable"
        if self.health.db_ping_ms > float(self.s.intel_worker_throttle_db_ms):
            return f"db ping {self.health.db_ping_ms} ms > {self.s.intel_worker_throttle_db_ms} ms"
        soft = getattr(self.s, "intel_worker_mem_soft_mb", None)
        rss = _rss_mb()
        if soft and rss is not None and rss > float(soft):
            return f"memory {rss:.0f} MB > soft limit {soft} MB"
        return await self.gate_reason()

    def quote_snapshot(self) -> dict[str, Any] | None:
        for j in self.jobs:
            eng = getattr(j.run, "__self__", None)
            q = getattr(eng, "quotes", None)
            if q is not None:
                return q.snapshot()
        return None

    async def gate_reason(self, now: Any = None) -> str | None:
        """Operational health gates (app.intel.health). Research only: a FAILing gate postpones engine passes here
        and is recorded like any throttle; nothing outside this worker is paused or changed."""
        if not bool(getattr(self.s, "intel_health_gates_enabled", True)):
            return None
        if time.monotonic() - self._gates_at >= float(getattr(self.s, "intel_health_gates_interval_s", 60.0)):
            self._gates_at = time.monotonic()
            from app.intel import health

            # CPU share is not measured (UNKNOWN, reported as such); the quota is enforced by resources.CpuBudget
            queue = {"depth": self.active_backlog(), "oldest_age_s": self.health.oldest_age_s,
                     "quotes": self.quote_snapshot(),
                     "cpu_share": None, "publisher": self.health.publisher}
            try:
                async with self.sf() as session:
                    m = await health.collect(session, now=now, worker_status={"at": time.time(), "rss_mb": _rss_mb()},
                                             queue=queue)
                self.gates = health.evaluate(m)
            except Exception:
                log.debug("health gates failed", exc_info=True)
                self.gates = {"status": "UNKNOWN", "research_action": "none", "reasons": [], "error": True}
            await self.record_alerts(self.gates)
        g = self.gates or {}
        if g.get("research_action") in ("throttle", "pause"):
            return f"health gate {g['research_action']}: " + "; ".join(g.get("reasons") or [])
        return None

    async def read_publisher(self) -> dict[str, Any] | None:
        """The scanner publisher's metrics (app.intel.bus.Publisher.report_once), with their age and the drop share
        over the last minute or so. {"missing": True} when the key is absent (the producer stopped reporting, or
        research hand-over is off), None when Redis could not be read."""
        try:
            raw = await self.bus.get(f"{self.prefix}:publisher:metrics")
        except Exception:
            self.health.publisher = None
            return None
        if not raw:
            self.health.publisher = {"missing": True} if self.wants("capture") or self.wants("tap") else None
            return self.health.publisher
        try:
            m = json.loads(raw)
            m["age_s"] = round(time.time() - float(m["at"]), 1)
            sub, drops = int(m["counters"]["submitted"]), int(m["drops"]["total"])
        except Exception:
            self.health.publisher = {"missing": True, "unreadable": True}
            return self.health.publisher
        self._pub_hist.append((str(m.get("epoch")), float(m["at"]), sub, drops))
        base = next((h for h in self._pub_hist if h[0] == m.get("epoch")), None)
        if base is not None and sub > base[2]:
            m["window"] = {"seconds": round(float(m["at"]) - base[1], 1), "submitted": sub - base[2],
                           "dropped": drops - base[3], "drop_share": round((drops - base[3]) / (sub - base[2]), 4)}
        else:
            m["window"] = {"seconds": 0.0, "submitted": 0, "dropped": 0, "drop_share": 0.0}
        self.health.publisher = m
        return m

    async def record_alerts(self, gates: dict[str, Any] | None) -> list[str]:
        """Every FAILing check becomes a `pipeline_alert` data-quality row (dashboard, watchdog) and a warning in the
        log, at most once per check per INTEL_PIPELINE_ALERT_REPEAT_S. Research only: nothing is paused here."""
        fails = [(k, c) for k, c in ((gates or {}).get("checks") or {}).items() if c.get("status") == "FAIL"]
        repeat = float(getattr(self.s, "intel_pipeline_alert_repeat_s", 600.0))
        now = time.monotonic()
        due = [(k, c) for k, c in fails if now - self._alert_at.get(k, -1e9) >= repeat]
        if not due:
            return []
        from app.intel.store import dq

        try:
            async with self.sf() as session:
                for k, c in due:
                    dq(session, "pipeline_alert", provider=k[:32],
                       detail={"check": k, "value": c.get("value"), "fail": c.get("fail"), "action": c.get("action")})
                await session.commit()
        except Exception:
            log.debug("could not record pipeline alerts", exc_info=True)
            return []
        for k, c in due:
            self._alert_at[k] = now
            log.warning("research pipeline alert: %s = %s (fail above %s)", k, c.get("value"), c.get("fail"))
        return [k for k, _ in due]

    async def note_throttle(self, reason: str, skipped: list[str]) -> None:
        if time.monotonic() - self._last_throttle_note < 60:
            return
        self._last_throttle_note = time.monotonic()
        from app.intel.store import dq

        try:
            async with self.sf() as session:
                dq(session, "research_throttled", provider="research_worker",
                   detail={"reason": reason, "skipped_passes": skipped,
                           "note": "engine passes postponed; hand-over consumption and sampling unchanged"})
                await session.commit()
        except Exception:
            log.debug("could not record throttling", exc_info=True)

    def status(self) -> dict[str, Any]:
        return {
            "consumer": self.consumer, "pid": os.getpid(), "at": time.time(), "started_at": self.health.started_at,
            "paused": self.health.paused, "throttled": self.health.throttled, "db_ping_ms": self.health.db_ping_ms,
            "backlog": self.health.backlog, "oldest_age_s": self.health.oldest_age_s, "shed_streams": self.health.shed,
            "rss_mb": _rss_mb(), "cpu_s": _cpu_s(),
            "streams": {k: {**c.stats, "consuming": self.wants(k),
                            "checkpoint_seq": c.cp.seq if c.cp else None} for k, c in self.consumers.items()},
            "jobs": {j.name: {"enabled": j.enabled(), "runs": j.runs, "skipped": j.skipped, "failures": j.failures,
                              "last_s": j.last_s, "interval_s": j.interval_s} for j in self.jobs},
            "flag_warnings": flag_warnings(self.s),
            "health_gates": self.gates,
            "publisher": self.health.publisher,
            "resources": {**(getattr(self, "resources", None) or {}),
                          "cpu_budget": (_budget().snapshot() if _budget() else None)},
            "guard": {k: (self.guard or {}).get(k) for k in ("level", "allowed", "reasons", "fail_safe", "profile")}
            if self.guard_required() else None,
            "skips": dict(self.skips),
            "providers": self.provider_status(),
        }

    def provider_status(self) -> dict[str, Any]:
        from app.intel.provider_budget import quota_share

        return {"max_share": quota_share(self.governors), "governors": [g.snapshot() for g in self.governors]}

    async def beat(self) -> None:
        self.health.beats += 1
        await self.read_publisher()
        st = self.status()
        hb = float(self.s.intel_worker_heartbeat_s)
        try:
            await self.bus.set(f"{self.prefix}:worker:hb:{self.consumer}", json.dumps(st).encode(), ttl_s=hb * 3)
            await self.bus.set(f"{self.prefix}:worker:status", json.dumps(st, default=str).encode(), ttl_s=hb * 3)
        except Exception:
            log.debug("heartbeat to redis failed", exc_info=True)
        try:
            write_health_file(str(self.s.intel_worker_health_file), {"at": st["at"], "paused": st["paused"]})
        except Exception:
            log.debug("heartbeat file failed", exc_info=True)
        if self.health.beats % 6 == 1:
            from app.intel.store import heartbeat

            try:
                async with self.sf() as session:
                    await heartbeat(session, "worker:research", **{k: v for k, v in st.items() if k != "jobs"},
                                    jobs=st["jobs"])
                    pub = self.health.publisher
                    if pub and not pub.get("missing"):
                        # the producer's own row, so dashboards and the host watchdog see it outside the benchmark
                        await heartbeat(session, "publisher:scanner", **pub)
                    await session.commit()
            except Exception:
                log.debug("db heartbeat failed", exc_info=True)

    # ---- loops -------------------------------------------------------------------------------------------------
    async def consume_once(self, block_ms: int = 1000) -> int:
        n = 0
        for kind, c in self.consumers.items():
            if self.stop_event.is_set():
                break
            if not self.wants(kind):
                continue
            if not await self.workload_allowed(STREAM_WORKLOAD.get(kind, kind)):
                self.note_skip(STREAM_WORKLOAD.get(kind, kind))
                continue
            n += await c.poll(count=10, block_ms=block_ms if n == 0 else 0)
        return n

    async def consume_forever(self) -> None:
        while not self.stop_event.is_set():
            try:
                if await self.paused():
                    await self.flush_skips()
                    await self._sleep(1.0)
                    continue
                if not any(self.wants(k) for k in self.consumers):
                    await self._sleep(5.0)
                    continue
                if await self.consume_once() == 0 and self.guard_required():
                    await self.flush_skips()
                    await self._sleep(0.5)
                b = _budget()
                if b is not None:
                    await b.wait()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("research bus pass failed")
                await self._sleep(2.0)

    async def run_jobs_once(self, now: float | None = None) -> list[str]:
        now = time.monotonic() if now is None else now
        due = [j for j in self.jobs if j.enabled() and now >= j.next_at]
        if not due:
            return []
        if await self.paused():
            if self.guard_required():           # research stack: every postponed pass is counted and recorded
                for j in due:
                    j.skipped += 1
                    j.next_at = now + min(j.interval_s, 30.0)
                    self.note_skip(JOB_WORKLOAD.get(j.name, j.name))
                await self.flush_skips()
            return []
        if self.guard_required():
            keep = []
            for j in due:
                if await self.workload_allowed(JOB_WORKLOAD.get(j.name, j.name)):
                    keep.append(j)
                else:
                    j.skipped += 1
                    j.next_at = now + min(j.interval_s, 30.0)
                    self.note_skip(JOB_WORKLOAD.get(j.name, j.name))
            await self.flush_skips()
            due = keep
            if not due:
                return []
        reason = await self.throttle_reason()
        self.health.throttled = reason
        if reason:
            for j in due:
                j.skipped += 1
                j.next_at = now + min(j.interval_s, 30.0)
            await self.note_throttle(reason, [j.name for j in due])
            return []
        ran = []
        for j in due:
            if self.stop_event.is_set():
                break
            t = time.monotonic()
            try:
                async with asyncio.timeout(j.timeout_s):
                    j.last = await j.run()
                j.runs += 1
                ran.append(j.name)
            except asyncio.CancelledError:
                raise
            except Exception:
                j.failures += 1
                log.exception("research job %s failed", j.name)
            j.last_s = round(time.monotonic() - t, 3)
            j.next_at = time.monotonic() + j.interval_s
        return ran

    async def jobs_forever(self) -> None:
        while not self.stop_event.is_set():
            try:
                await self.run_jobs_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("research job loop failed")
            await self._sleep(1.0)

    async def beat_forever(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.health.backlog = await self.backlog()
                await self.beat()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("heartbeat failed", exc_info=True)
            await self._sleep(float(self.s.intel_worker_heartbeat_s))

    async def _sleep(self, s: float) -> None:
        try:
            await asyncio.wait_for(self.stop_event.wait(), timeout=s)
        except TimeoutError:
            pass

    async def run(self) -> None:
        log.info("research worker %s started (capture=%s discovery=%s outcomes=%s sm=%s early=%s alpha_v2=%s)",
                 self.consumer, self.s.intel_capture_enabled, self.s.intel_discovery_enabled,
                 self.s.intel_outcomes_enabled, self.s.intel_sm_enabled, self.s.intel_early_enabled,
                 self.s.intel_alpha_v2_enabled)
        for w in flag_warnings(self.s):
            log.warning("feature flags: %s", w)
        await self.beat()
        await asyncio.gather(self.consume_forever(), self.jobs_forever(), self.beat_forever())
        log.info("research worker %s stopped", self.consumer)

    def stop(self) -> None:
        self.stop_event.set()


def _budget() -> Any:
    from app.intel.resources import budget

    return budget()


def flag_warnings(s: Any) -> list[str]:
    """Feature-flag validation: combinations that run work without the inputs it needs, or flags with no effect.
    Logged at start and shown on the research dashboard (worker status); nothing is switched on or off here."""
    out = []
    if s.intel_alpha_v2_enabled:
        if not s.intel_capture_enabled:
            out.append("INTEL_ALPHA_V2_ENABLED without INTEL_CAPTURE_ENABLED: no V1 snapshots, few candidates")
        if not s.intel_outcomes_enabled:
            out.append("INTEL_ALPHA_V2_ENABLED without INTEL_OUTCOMES_ENABLED: shadow events get no measured outcome")
        if not (s.intel_sm_enabled or s.intel_early_enabled):
            out.append("INTEL_ALPHA_V2_ENABLED without Smart Money or early discovery: opportunity evidence is thin")
    if s.intel_early_enabled and not s.intel_discovery_enabled:
        out.append("INTEL_EARLY_ENABLED without INTEL_DISCOVERY_ENABLED: no discovery tap, no ticks")
    if getattr(s, "intel_quotes_enabled", False) and not s.intel_alpha_v2_enabled:
        out.append("INTEL_QUOTES_ENABLED without INTEL_ALPHA_V2_ENABLED: quotes are only fetched for Alpha V2")
    if (getattr(s, "intel_worker_cpu_quota", None) or 0) > 0 and str(getattr(s, "intel_offload", "")) == "process":
        out.append("a CPU quota with INTEL_OFFLOAD=process: the worker switches offload to inline so the quota "
                   "sees all research CPU")
    return out


def default_jobs(settings: Any, sf: Any, cache: Any, dex: Any) -> list[Job]:
    from app.intel.early.engine import from_settings as early_engine
    from app.intel.outcomes import OutcomeTracker, dexscreener_fetch
    from app.intel.sm.engine import from_settings as sm_engine

    s = settings
    outcomes = OutcomeTracker(s, sf, dexscreener_fetch(dex))
    sm = sm_engine(s, sf, cache)
    early = early_engine(s, sf, None, cache)       # the tap arrives over the bus (ResearchWorker.handle_tap)
    jobs = [
        Job("outcomes", lambda: bool(s.intel_outcomes_enabled), float(s.intel_outcome_interval_seconds),
            outcomes.run_once),
        Job("daily", lambda: bool(s.intel_outcomes_enabled), 6 * 3600.0, lambda: _daily(s, sf)),
        Job("smart_money", lambda: bool(s.intel_sm_enabled), float(s.intel_sm_interval_seconds), sm.run_once,
            timeout_s=float(s.intel_sm_run_timeout_seconds)),
        Job("early", lambda: bool(s.intel_early_enabled), float(s.intel_early_interval_seconds), early.run_once,
            timeout_s=float(s.intel_sm_run_timeout_seconds)),
    ]
    try:
        from app.intel.alpha.engine import from_settings as alpha_engine

        av2 = alpha_engine(s, sf, cache)
        jobs.append(Job("alpha_v2", lambda: bool(s.intel_alpha_v2_enabled), float(s.intel_alpha_v2_interval_seconds),
                        av2.run_once, timeout_s=float(s.intel_sm_run_timeout_seconds)))
    except ImportError:          # pragma: no cover - during partial deployments
        log.warning("alpha v2 engine not available")
    return jobs


async def _daily(s: Any, sf: Any) -> dict[str, Any]:
    from app.intel.retention import apply_retention
    from app.intel.wallets import snapshot_wallets

    async with sf() as session:
        await snapshot_wallets(session)
        await apply_retention(session, s)
        await session.commit()
    return {"ok": True}


def write_health_file(path: str, body: dict) -> None:
    """Atomic write: a private temp file in the same directory, then rename over the target. A rename replaces a
    symlink planted at `path` instead of writing through it, and a reader never sees a half-written file."""
    import tempfile

    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".hb-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(body))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def health_check(settings: Any, now: float | None = None) -> tuple[bool, str]:
    path = str(settings.intel_worker_health_file)
    try:
        with open(path, encoding="utf-8") as f:
            at = float(json.loads(f.read())["at"])
    except Exception as e:
        return False, f"no heartbeat file ({type(e).__name__})"
    age = (now or time.time()) - at
    limit = float(settings.intel_worker_heartbeat_s) * 3 + 5
    return age <= limit, f"heartbeat {age:.0f}s ago (limit {limit:.0f}s)"


def _isolate_settings() -> Any:
    """Build the worker's settings from its environment only, and make every later get_settings() return them, so
    no module imported afterwards reads backend/.env (which holds the trading secrets)."""
    from functools import lru_cache

    import app.config as C
    from app.intel.worker_env import worker_settings

    ws = worker_settings()
    C.get_settings = lru_cache(lambda: ws)
    return ws


async def _main() -> int:
    s = _isolate_settings()
    from app.intel import resources

    if bool(getattr(s, "intel_guard_required", False)):
        # single-VPS research stack: the profile decides every research flag and budget (app.intel.guard)
        from app.intel.guard import PARTIAL_PROFILES, profile_settings

        s = s.model_copy(update=profile_settings(s.intel_research_profile))
        log.info("research profile %s (guard required)", s.intel_research_profile)
        partial = PARTIAL_PROFILES.get(str(s.intel_research_profile).strip().lower())
        if partial:
            log.warning("research profile %s is a %s", s.intel_research_profile, partial)
    s, res_report = resources.apply(s)
    if res_report["cpu_quota"] > 0 and str(s.intel_offload) == "process":
        # a pool process's CPU is not this process's CPU: run research inline so the budget bounds all of it
        s = s.model_copy(update={"intel_offload": "inline"})
        res_report["offload"] = "inline (forced by the CPU quota)"
    log.info("research worker resources: %s", res_report)
    from app.cache import Cache
    from app.intel.bus import RedisBus
    from app.intel.db import research_sessionmaker
    from app.scanner_worker import DexScreenerClient, Http

    if not s.redis_url:
        log.error("research worker needs REDIS_URL (the research bus)")
        return EX_CONFIG
    from app.config import RedisCredentialsError

    try:
        # its own ACL user (REDIS_USERNAME, REDIS_PASSWORD_FILE): the research bus and provider budgets only
        dsn = s.redis_dsn()
    except RedisCredentialsError as e:
        log.error("research worker refuses to start: %s", e)
        return EX_CONFIG
    bus = RedisBus(dsn)
    sf = research_sessionmaker(s)
    cache = Cache(s.redis_url, settings=s)
    http = Http(s)
    worker = ResearchWorker(s, bus, sf, jobs=default_jobs(s, sf, cache, DexScreenerClient(http)))
    if bool(getattr(s, "intel_guard_required", False)):
        from app.intel.provider_budget import Governor

        for j in worker.jobs:
            eng = getattr(j.run, "__self__", None)
            if j.name == "outcomes" and eng is not None and hasattr(eng, "governor"):
                eng.governor = Governor.for_provider("dexscreener")
                worker.governors.append(eng.governor)
    worker.resources = res_report
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, worker.stop)
        except (NotImplementedError, RuntimeError):     # Windows
            pass
    try:
        await worker.run()
    finally:
        from app.intel.pace import _reset_pool

        _reset_pool()
        await http.close()
        await cache.close()
        await bus.close()
        from app.intel.db import _ENGINES

        for eng in _ENGINES.values():
            await eng.dispose()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Sirb research worker (research only; never trades)")
    p.add_argument("--health", action="store_true", help="exit 0 if the heartbeat is fresh (container check)")
    args = p.parse_args(argv)
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.health:
        from app.config import Settings

        ok, why = health_check(Settings(_env_file=None))
        print(why)
        return 0 if ok else 1
    from app.intel.worker_env import SecretLeak

    try:
        return asyncio.run(_main())
    except SecretLeak as e:
        log.error("%s", e)
        return EX_CONFIG
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
