"""Research transport between the scanner process and the research worker process (Phase 7).

The scanner and the live trader share one asyncio loop. Research used to run on that loop too; Phase 5 paced it
and moved its CPU work to a helper process, but I/O and scheduling still competed. Now the scanner only *hands
over* what it already holds (one cycle's capture, discovery-tap batches) and the research worker process
(`python -m app.intel.worker`) does everything else.

Transport: Redis Streams (the Redis the API already uses), one stream per message kind, one consumer group.

Guarantees
* bounded everywhere: the scanner-side hand-over queue (INTEL_BUS_LOCAL_QUEUE messages), each stream
  (INTEL_BUS_MAX_BACKLOG undelivered + pending entries; acknowledged entries are deleted), the dead-letter
  stream (INTEL_BUS_DLQ_MAX);
* backpressure never blocks the scanner: a full queue or a full stream drops the message and *counts* it; the
  next message that gets through carries `dropped_before`, so the worker records a gap row; nothing is lost
  silently;
* delivery is at least once: a message is acknowledged only after its handler committed. A worker that dies
  leaves its messages pending; on restart it re-reads its own pending entries first, and live workers reclaim
  entries another consumer left idle for INTEL_BUS_CLAIM_IDLE_MS (XAUTOCLAIM);
* idempotent processing: every message has a deterministic key, and every handler writes with unique keys and
  ON CONFLICT DO NOTHING, so a redelivery inserts nothing new;
* retry limit and dead letters: a message delivered more than INTEL_BUS_MAX_RETRIES times, or one that cannot
  be decoded, moves to the `<prefix>:dlq` stream with the error, is acknowledged and counted;
* explicit recovery: messages carry the producer's boot id (`epoch`) and a per-stream sequence number. The worker
  checkpoints the last (epoch, seq) per stream in the database; a jump in seq means entries were lost after
  publishing (Redis restarted: it runs without persistence) and is recorded as a `transport_gap` with the time
  window, never ignored.

Messages are JSON, zlib-compressed. No pickle: a compromised Redis must not mean code execution in the worker.
`MemoryBus` implements the same semantics in process for tests.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
import zlib
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Awaitable, Callable

log = logging.getLogger("intel.bus")

ENVELOPE_VERSION = "1"
STREAMS = ("capture", "tap", "trades")
GROUP = "intel-workers"


class DecodeError(Exception):
    pass


# ---- codec ---------------------------------------------------------------------------------------------------
def _default(o: Any) -> Any:
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, (datetime, date)):
        return o.isoformat()
    if isinstance(o, Enum):
        return o.value
    if isinstance(o, (set, frozenset, tuple)):
        return list(o)
    if isinstance(o, bytes):
        return o.decode("utf-8", "replace")
    raise TypeError(f"not JSON serialisable: {type(o).__name__}")


def dumps(body: Any) -> bytes:
    return zlib.compress(json.dumps(body, default=_default, separators=(",", ":")).encode(), 3)


def loads(raw: bytes) -> Any:
    return json.loads(zlib.decompress(raw))


@dataclass
class Message:
    kind: str
    key: str
    body: Any
    epoch: str = ""
    seq: int = 0
    produced_at: float = 0.0
    dropped_before: int = 0
    raw: bytes | None = None        # encoded body (set by encode / decode)

    def fields(self) -> dict[str, bytes]:
        raw = self.raw if self.raw is not None else dumps(self.body)
        return {"v": ENVELOPE_VERSION.encode(), "kind": self.kind.encode(), "key": self.key.encode()[:200],
                "epoch": self.epoch.encode(), "seq": str(self.seq).encode(),
                "at": repr(self.produced_at).encode(), "dropped": str(self.dropped_before).encode(), "body": raw}


def _b(v: Any) -> bytes:
    return v if isinstance(v, bytes) else str(v).encode()


def decode(fields: dict[Any, Any]) -> Message:
    try:
        f = {(_b(k)).decode(): v for k, v in fields.items()}
        if _b(f.get("v", b"")).decode() != ENVELOPE_VERSION:
            raise DecodeError(f"unknown envelope version {f.get('v')!r}")
        raw = _b(f["body"])
        return Message(kind=_b(f["kind"]).decode(), key=_b(f["key"]).decode(), body=loads(raw),
                       epoch=_b(f.get("epoch", b"")).decode(), seq=int(_b(f.get("seq", b"0"))),
                       produced_at=float(_b(f.get("at", b"0"))), dropped_before=int(_b(f.get("dropped", b"0"))),
                       raw=raw)
    except DecodeError:
        raise
    except Exception as e:
        raise DecodeError(f"{type(e).__name__}: {e}"[:300]) from e


# ---- transports ------------------------------------------------------------------------------------------------
class MemoryBus:
    """In-process implementation with Redis Streams semantics (tests, benchmarks without Redis)."""

    def __init__(self) -> None:
        self.streams: dict[str, OrderedDict[str, dict]] = {}
        self._trimmed: dict[str, list[str]] = {}
        self.groups: dict[tuple[str, str], dict[str, Any]] = {}
        self.kv: dict[str, tuple[bytes, float | None]] = {}
        self._n = 0
        self.fail_next_add = 0

    def _now_ms(self) -> int:
        return int(time.time() * 1000)

    async def add(self, stream: str, fields: dict[str, bytes], maxlen: int | None = None) -> str:
        if self.fail_next_add:
            self.fail_next_add -= 1
            raise ConnectionError("simulated redis failure")
        s = self.streams.setdefault(stream, OrderedDict())
        self._n += 1
        mid = f"{self._now_ms()}-{self._n}"
        s[mid] = dict(fields)
        while maxlen is not None and len(s) > maxlen:
            s.popitem(last=False)
        return mid

    async def xlen(self, stream: str) -> int:
        return len(self.streams.get(stream, {}))

    async def oldest_ms(self, stream: str) -> int | None:
        """Time (epoch ms, from the entry id) of the oldest entry not yet acknowledged."""
        s = self.streams.get(stream)
        return int(next(iter(s)).split("-")[0]) if s else None

    async def ensure_group(self, stream: str, group: str) -> None:
        self.streams.setdefault(stream, OrderedDict())
        self.groups.setdefault((stream, group), {"delivered": set(), "pel": {}})

    async def read_new(self, stream: str, group: str, consumer: str, count: int, block_ms: int = 0
                       ) -> list[tuple[str, dict]]:
        g = self.groups[(stream, group)]
        out = []
        for mid, f in list(self.streams.get(stream, {}).items()):
            if mid in g["delivered"]:
                continue
            g["delivered"].add(mid)
            g["pel"][mid] = [consumer, self._now_ms(), 1]
            out.append((mid, f))
            if len(out) >= count:
                break
        if not out and block_ms:
            await asyncio.sleep(min(block_ms, 50) / 1000)
        return out

    async def read_pending(self, stream: str, group: str, consumer: str, count: int) -> list[tuple[str, dict]]:
        g = self.groups[(stream, group)]
        s = self.streams.get(stream, {})
        out = []
        for mid, p in list(g["pel"].items()):
            if p[0] == consumer and mid not in s:          # trimmed while pending (Redis returns nil fields)
                del g["pel"][mid]
                self._trimmed.setdefault(stream, []).append(mid)
            elif p[0] == consumer:
                p[1], p[2] = self._now_ms(), p[2] + 1
                out.append((mid, s[mid]))
                if len(out) >= count:
                    break
        return out

    def pop_trimmed(self, stream: str) -> list[str]:
        return self._trimmed.pop(stream, [])

    async def claim(self, stream: str, group: str, consumer: str, min_idle_ms: int, count: int
                    ) -> list[tuple[str, dict]]:
        g = self.groups[(stream, group)]
        s = self.streams.get(stream, {})
        now = self._now_ms()
        out = []
        for mid, p in list(g["pel"].items()):
            if mid not in s:              # trimmed while pending: XAUTOCLAIM drops it from the PEL too
                del g["pel"][mid]
                self._trimmed.setdefault(stream, []).append(mid)
                continue
            if now - p[1] >= min_idle_ms:
                g["pel"][mid] = [consumer, now, p[2] + 1]
                out.append((mid, s[mid]))
                if len(out) >= count:
                    break
        return out

    async def deliveries(self, stream: str, group: str, ids: list[str]) -> dict[str, int]:
        g = self.groups[(stream, group)]
        return {i: g["pel"][i][2] for i in ids if i in g["pel"]}

    async def ack(self, stream: str, group: str, ids: list[str]) -> None:
        g = self.groups[(stream, group)]
        s = self.streams.get(stream, {})
        for i in ids:
            g["pel"].pop(i, None)
            s.pop(i, None)                # acknowledged entries are deleted: stream length == backlog

    async def pending_count(self, stream: str, group: str) -> int:
        g = self.groups.get((stream, group))
        return len(g["pel"]) if g else 0

    async def set(self, key: str, value: bytes, ttl_s: float | None = None) -> None:
        self.kv[key] = (value, time.time() + ttl_s if ttl_s else None)

    async def get(self, key: str) -> bytes | None:
        v = self.kv.get(key)
        if v is None or (v[1] is not None and v[1] < time.time()):
            return None
        return v[0]

    async def keys(self, prefix: str) -> list[str]:
        return [k for k in self.kv if k.startswith(prefix) and await self.get(k) is not None]

    async def range(self, stream: str, count: int) -> list[tuple[str, dict]]:
        return list(self.streams.get(stream, {}).items())[-count:]

    async def delete(self, *names: str) -> None:
        for n in names:
            self.streams.pop(n, None)
            self.kv.pop(n, None)
            for k in [k for k in self.groups if k[0] == n]:
                del self.groups[k]

    async def close(self) -> None:
        pass


class RedisBus:
    """Redis Streams. `decode_responses=False`: bodies are binary."""

    def __init__(self, url_or_client: Any) -> None:
        if isinstance(url_or_client, str):
            import redis.asyncio as aioredis

            self.r = aioredis.from_url(url_or_client, decode_responses=False, socket_timeout=5,
                                       socket_connect_timeout=5, health_check_interval=30)
        else:
            self.r = url_or_client
        self._trimmed: dict[str, list[str]] = {}

    async def add(self, stream: str, fields: dict[str, bytes], maxlen: int | None = None) -> str:
        mid = await self.r.xadd(stream, fields, maxlen=maxlen, approximate=False)
        return _b(mid).decode()

    async def xlen(self, stream: str) -> int:
        return int(await self.r.xlen(stream))

    async def oldest_ms(self, stream: str) -> int | None:
        """Acknowledged entries are deleted, so the first entry is the oldest unprocessed one."""
        rows = await self.r.xrange(stream, min="-", max="+", count=1)
        return int(_b(rows[0][0]).decode().split("-")[0]) if rows else None

    async def ensure_group(self, stream: str, group: str) -> None:
        try:
            await self.r.xgroup_create(stream, group, id="0", mkstream=True)
        except Exception as e:     # BUSYGROUP: exists already
            if "BUSYGROUP" not in str(e):
                raise

    @staticmethod
    def _entries(resp: Any) -> list[tuple[str, dict]]:
        out = []
        for _stream, entries in resp or []:
            for mid, f in entries:
                if f is None:          # deleted while pending
                    continue
                out.append((_b(mid).decode(), f))
        return out

    async def read_new(self, stream: str, group: str, consumer: str, count: int, block_ms: int = 0
                       ) -> list[tuple[str, dict]]:
        return self._entries(await self.r.xreadgroup(group, consumer, {stream: ">"}, count=count,
                                                     block=block_ms or None))

    async def read_pending(self, stream: str, group: str, consumer: str, count: int) -> list[tuple[str, dict]]:
        resp = await self.r.xreadgroup(group, consumer, {stream: "0"}, count=count)
        gone = [_b(mid).decode() for _s, entries in resp or [] for mid, f in entries if f is None]
        if gone:        # pending, but trimmed from the stream: acknowledge (nothing to process) and report
            self._trimmed.setdefault(stream, []).extend(gone)
            await self.r.xack(stream, group, *gone)
        return self._entries(resp)

    def pop_trimmed(self, stream: str) -> list[str]:
        return self._trimmed.pop(stream, [])

    async def claim(self, stream: str, group: str, consumer: str, min_idle_ms: int, count: int
                    ) -> list[tuple[str, dict]]:
        resp = await self.r.xautoclaim(stream, group, consumer, min_idle_time=min_idle_ms, start_id="0-0",
                                       count=count)
        entries = resp[1] if resp and len(resp) > 1 else []
        # Redis 7 returns the ids of pending entries that were trimmed (deleted) as a third element, and removes
        # them from the PEL: they are lost, and they must be reported, not skipped silently
        deleted = list(resp[2]) if resp and len(resp) > 2 and resp[2] else []
        deleted += [m for m, f in entries if f is None]
        if deleted:
            self._trimmed.setdefault(stream, []).extend(_b(m).decode() for m in deleted)
        return [(_b(m).decode(), f) for m, f in entries if f is not None]

    async def deliveries(self, stream: str, group: str, ids: list[str]) -> dict[str, int]:
        out = {}
        for i in ids:
            rows = await self.r.xpending_range(stream, group, min=i, max=i, count=1)
            if rows:
                out[i] = int(rows[0]["times_delivered"])
        return out

    async def ack(self, stream: str, group: str, ids: list[str]) -> None:
        if ids:
            async with self.r.pipeline(transaction=True) as p:
                p.xack(stream, group, *ids)
                p.xdel(stream, *ids)
                await p.execute()

    async def pending_count(self, stream: str, group: str) -> int:
        try:
            info = await self.r.xpending(stream, group)
        except Exception:
            return 0
        return int(info.get("pending", 0) if isinstance(info, dict) else 0)

    async def set(self, key: str, value: bytes, ttl_s: float | None = None) -> None:
        await self.r.set(key, value, ex=int(ttl_s) if ttl_s else None)

    async def get(self, key: str) -> bytes | None:
        return await self.r.get(key)

    async def keys(self, prefix: str) -> list[str]:
        out = []
        async for k in self.r.scan_iter(match=prefix + "*", count=100):
            out.append(_b(k).decode())
        return out

    async def range(self, stream: str, count: int) -> list[tuple[str, dict]]:
        return [(_b(m).decode(), f) for m, f in await self.r.xrevrange(stream, count=count)][::-1]

    async def delete(self, *names: str) -> None:
        if names:
            await self.r.delete(*names)

    async def close(self) -> None:
        try:
            await self.r.aclose()
        except Exception:
            pass


def stream_name(prefix: str, kind: str) -> str:
    return f"{prefix}:{kind}"


def bus_from_settings(settings: Any) -> Any | None:
    """The research bus with this process's Redis ACL user (Settings.redis_dsn: REDIS_USERNAME and the password in
    REDIS_PASSWORD_FILE), or None without REDIS_URL. Raises app.config.RedisCredentialsError when a password file is
    configured but unusable: never connect without the credentials (fail closed)."""
    url = getattr(settings, "redis_url", None)
    if not url:
        return None
    dsn = getattr(settings, "redis_dsn", None)
    return RedisBus(dsn() if callable(dsn) else url)


# ---- producer (scanner process) --------------------------------------------------------------------------------
def percentiles(xs: Any) -> dict[str, Any]:
    """p50 / p95 / p99 / max of a sample window (nearest rank); None with fewer than 20 samples."""
    s = sorted(xs)
    n = len(s)
    if n < 20:
        return {"n": n, "p50": None, "p95": None, "p99": None, "max": round(s[-1], 2) if s else None}

    def rank(p: float) -> float:
        return round(s[min(n - 1, max(0, int(-(-p * n // 1)) - 1))], 2)
    return {"n": n, "p50": rank(0.50), "p95": rank(0.95), "p99": rank(0.99), "max": round(s[-1], 2)}


@dataclass
class _Out:
    kind: str
    key: str
    build: Callable[[], Any]      # produces the JSON body; runs on the publisher task, not on hand-over
    queued_at: float = field(default_factory=time.perf_counter)


class Publisher:
    """Scanner side. `submit` is the whole hand-over: a bounded deque append (microseconds), never I/O, never
    raises. A background task builds, compresses and publishes. Every message that does not reach Redis is
    counted per stream and reported on the next message that does (`dropped_before`)."""

    def __init__(self, bus: Any, settings: Any, *, clock: Callable[[], float] = time.time) -> None:
        self.bus = bus
        self.s = settings
        self.prefix = str(getattr(settings, "intel_bus_prefix", "sirb:intel"))
        self.max_backlog = int(getattr(settings, "intel_bus_max_backlog", 2000))
        self.q: deque[_Out] = deque()
        self.qmax = max(1, int(getattr(settings, "intel_bus_local_queue", 64)))
        self.epoch = uuid.uuid4().hex[:16]
        self.seq: dict[str, int] = {}
        self.pending_drops: dict[str, int] = {}
        self.stats: dict[str, int] = {"submitted": 0, "published": 0, "dropped_local_queue": 0,
                                      "dropped_backlog": 0, "dropped_error": 0, "build_errors": 0}
        self.handover_us: deque[float] = deque(maxlen=2000)
        self.publish_ms: deque[float] = deque(maxlen=2000)
        self._wake = asyncio.Event()
        self._down_until = 0.0
        self.clock = clock

    def _drop(self, kind: str, why: str) -> None:
        self.pending_drops[kind] = self.pending_drops.get(kind, 0) + 1
        self.stats[why] += 1

    def submit(self, kind: str, key: str, build: Callable[[], Any]) -> bool:
        t = time.perf_counter()
        try:
            self.stats["submitted"] += 1
            if len(self.q) >= self.qmax:
                self._drop(kind, "dropped_local_queue")
                return False
            self.q.append(_Out(kind, key, build))
            self._wake.set()
            return True
        except Exception:          # never let research break the scanner
            return False
        finally:
            self.handover_us.append((time.perf_counter() - t) * 1e6)

    async def publish_one(self, item: _Out) -> bool:
        stream = stream_name(self.prefix, item.kind)
        try:
            body = item.build()
            if asyncio.iscoroutine(body):
                body = await body
        except Exception:
            log.warning("research message %s could not be built", item.kind, exc_info=True)
            self._drop(item.kind, "build_errors")
            return False
        t0 = time.perf_counter()
        try:
            raw = await asyncio.to_thread(dumps, body)         # zlib releases the GIL
        except Exception:
            log.warning("research message %s could not be encoded", item.kind, exc_info=True)
            self._drop(item.kind, "build_errors")
            return False
        if self.clock() < self._down_until:
            self._drop(item.kind, "dropped_error")
            return False
        try:
            if await self.bus.xlen(stream) >= self.max_backlog:
                self._drop(item.kind, "dropped_backlog")
                return False
            seq = self.seq.get(item.kind, 0) + 1
            msg = Message(kind=item.kind, key=item.key, body=None, epoch=self.epoch, seq=seq,
                          produced_at=self.clock(), dropped_before=self.pending_drops.get(item.kind, 0), raw=raw)
            # hard bound even if the check above races; a trim shows up as a sequence gap at the worker
            await self.bus.add(stream, msg.fields(), maxlen=self.max_backlog + 100)
        except Exception as e:
            log.warning("research bus unavailable (%s); dropping and counting for 5 s", type(e).__name__)
            self._down_until = self.clock() + 5.0
            self._drop(item.kind, "dropped_error")
            return False
        self.seq[item.kind] = seq
        self.pending_drops[item.kind] = 0
        self.stats["published"] += 1
        self.publish_ms.append((time.perf_counter() - t0) * 1000)
        return True

    async def flush(self) -> None:
        while self.q:
            await self.publish_one(self.q.popleft())
            await asyncio.sleep(0)

    async def run_forever(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            try:
                await self.flush()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("research publisher pass failed")

    def metrics(self) -> dict[str, Any]:
        """Producer-side metrics, measured on real hand-overs (not only in the benchmark): hand-over latency
        percentiles, local queue depth and oldest item, publish latency, drops by reason, publish failures, overflow,
        sequence per stream. Cheap (sorts at most 2,000 floats); called every INTEL_PUBLISHER_METRICS_S."""
        st = dict(self.stats)
        oldest = self.q[0].queued_at if self.q else None
        return {
            "at": self.clock(), "epoch": self.epoch, "counters": st,
            "queue": {"depth": len(self.q), "max": self.qmax,
                      "oldest_age_ms": round((time.perf_counter() - oldest) * 1000, 1) if oldest is not None else 0.0},
            "handover_us": percentiles(self.handover_us),
            "publish_ms": percentiles(self.publish_ms),
            "drops": {"local_queue_overflow": st["dropped_local_queue"], "stream_backlog_overflow": st["dropped_backlog"],
                      "publish_failures": st["dropped_error"], "build_errors": st["build_errors"],
                      "total": st["dropped_local_queue"] + st["dropped_backlog"] + st["dropped_error"]
                      + st["build_errors"]},
            "pending_drops": dict(self.pending_drops), "seq": dict(self.seq),
            "bus_down": self.clock() < self._down_until,
        }

    async def report_once(self) -> bool:
        """Write metrics() to `<prefix>:publisher:metrics` (TTL three intervals: a missing key means the producer
        is not reporting). Never raises: metrics must not disturb the scanner."""
        try:
            ttl = 3 * float(getattr(self.s, "intel_publisher_metrics_s", 15.0))
            await self.bus.set(f"{self.prefix}:publisher:metrics", json.dumps(self.metrics()).encode(), ttl_s=ttl)
            return True
        except Exception:
            log.debug("publisher metrics not written", exc_info=True)
            return False

    async def report_forever(self) -> None:
        while True:
            await self.report_once()
            await asyncio.sleep(float(getattr(self.s, "intel_publisher_metrics_s", 15.0)))

    def snapshot(self) -> dict[str, Any]:
        hs = sorted(self.handover_us)
        return {**self.stats, "queued": len(self.q), "epoch": self.epoch, "seq": dict(self.seq),
                "pending_drops": dict(self.pending_drops),
                "handover_p95_us": round(hs[int(len(hs) * 0.95) - 1], 2) if len(hs) >= 20 else None}


# ---- consumer (research worker process) -------------------------------------------------------------------------
Handler = Callable[[Message], Awaitable[None]]


@dataclass
class Checkpoint:
    epoch: str = ""
    seq: int = 0
    produced_at: float = 0.0
    last_id: str = ""


class Consumer:
    """Worker side of one stream: recovery of own pending entries, reclaiming from dead consumers, retry limit,
    dead letters, gap detection, acknowledgement after the handler committed."""

    def __init__(self, bus: Any, settings: Any, kind: str, handler: Handler, *, consumer: str,
                 on_gap: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
                 load_cp: Callable[[str], Awaitable[Checkpoint]] | None = None,
                 save_cp: Callable[[str, Checkpoint], Awaitable[None]] | None = None) -> None:
        self.bus = bus
        self.kind = kind
        self.prefix = str(getattr(settings, "intel_bus_prefix", "sirb:intel"))
        self.stream = stream_name(self.prefix, kind)
        self.dlq = stream_name(self.prefix, "dlq")
        self.handler = handler
        self.consumer = consumer
        self.max_retries = max(1, int(getattr(settings, "intel_bus_max_retries", 5)))
        self.transient: dict[str, int] = {}
        self.outage_until = 0.0
        self.outage_backoff_s = 0.5
        self.claim_idle_ms = int(getattr(settings, "intel_bus_claim_idle_ms", 60_000))
        self.dlq_max = int(getattr(settings, "intel_bus_dlq_max", 1000))
        self.on_gap = on_gap
        self.load_cp = load_cp
        self.save_cp = save_cp
        self.cp: Checkpoint | None = None
        self.stats: dict[str, int] = {"processed": 0, "failed": 0, "dead_lettered": 0, "recovered": 0,
                                      "claimed": 0, "gaps": 0, "lost_messages": 0, "producer_dropped": 0,
                                      "transient_failures": 0}
        self._last_claim = 0.0
        self._recovered = False

    async def start(self) -> None:
        await self.bus.ensure_group(self.stream, GROUP)
        if self.cp is None:
            self.cp = await self.load_cp(self.kind) if self.load_cp else Checkpoint()

    async def _dead_letter(self, mid: str, fields: dict, reason: str) -> None:
        try:
            await self.bus.add(self.dlq, {"stream": self.stream.encode(), "id": mid.encode(),
                                          "reason": reason.encode()[:500], **{f"f_{_b(k).decode()}": _b(v)
                                                                              for k, v in fields.items()}},
                               maxlen=self.dlq_max)
        finally:
            await self.bus.ack(self.stream, GROUP, [mid])
        self.stats["dead_lettered"] += 1
        if self.on_gap:
            await self.on_gap("dead_letter", {"stream": self.kind, "id": mid, "reason": reason[:300]})

    async def _gaps(self, m: Message) -> None:
        cp = self.cp or Checkpoint()
        if m.dropped_before > 0:
            self.stats["producer_dropped"] += m.dropped_before
            self.stats["gaps"] += 1
            if self.on_gap:
                await self.on_gap("producer_dropped", {"stream": self.kind, "messages": m.dropped_before,
                                                       "until": m.produced_at, "since": cp.produced_at or None})
        if cp.epoch == m.epoch and m.seq > cp.seq + 1:
            lost = m.seq - cp.seq - 1
            self.stats["lost_messages"] += lost
            self.stats["gaps"] += 1
            if self.on_gap:
                await self.on_gap("transport_gap", {"stream": self.kind, "messages": lost, "since": cp.produced_at,
                                                    "until": m.produced_at, "after_seq": cp.seq})
        elif cp.epoch and cp.epoch != m.epoch and m.seq > 1:
            # a new producer whose first messages never arrived (e.g. Redis restarted in between)
            self.stats["lost_messages"] += m.seq - 1
            self.stats["gaps"] += 1
            if self.on_gap:
                await self.on_gap("transport_gap", {"stream": self.kind, "messages": m.seq - 1,
                                                    "since": cp.produced_at, "until": m.produced_at,
                                                    "new_producer": True})

    async def _transient_count(self, mid: str) -> int:
        if mid in self.transient:
            return self.transient[mid]
        try:
            v = await self.bus.get(f"{self.stream}:transient:{mid}")
        except Exception:
            v = None
        self.transient[mid] = int(v) if v else 0
        return self.transient[mid]

    async def _note_transient(self, mid: str) -> None:
        self.transient[mid] = self.transient.get(mid, 0) + 1
        try:      # kept in Redis too, so a restart during an outage does not turn deliveries into dead letters
            await self.bus.set(f"{self.stream}:transient:{mid}", str(self.transient[mid]).encode(), ttl_s=7 * 86400)
        except Exception:
            pass
        self.outage_backoff_s = min(30.0, max(1.0, self.outage_backoff_s * 2))
        self.outage_until = time.monotonic() + self.outage_backoff_s
        self.stats["transient_failures"] = self.stats.get("transient_failures", 0) + 1

    async def _one(self, mid: str, fields: dict, deliveries: int) -> bool:
        # deliveries that failed because the database / network was down do not count against the message
        deliveries = max(1, deliveries - await self._transient_count(mid))
        if deliveries > self.max_retries:
            await self._dead_letter(mid, fields, f"retry limit: delivered {deliveries} times")
            return False
        try:
            m = decode(fields)
        except DecodeError as e:
            await self._dead_letter(mid, fields, f"undecodable: {e}")
            return False
        cp = self.cp or Checkpoint()
        fresh = (m.epoch != cp.epoch) or m.seq > cp.seq
        if fresh:
            await self._gaps(m)
        try:
            await self.handler(m)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if is_transient(e):
                # infrastructure, not the message: keep it pending, back off, never dead-letter it for this
                await self._note_transient(mid)
                log.warning("research %s message %s: transient failure (%s); backing off %.0fs", self.kind, mid,
                            type(e).__name__, self.outage_backoff_s)
                return False
            self.stats["failed"] += 1
            log.warning("research %s message %s failed (delivery %d): %s", self.kind, mid, deliveries,
                        type(e).__name__)
            if deliveries >= self.max_retries:
                await self._dead_letter(mid, fields, f"handler failed {deliveries} times: {type(e).__name__}: {e}")
            return False                 # stays pending; redelivered on recovery / claim
        await self.bus.ack(self.stream, GROUP, [mid])
        self.stats["processed"] += 1
        self.outage_backoff_s = 0.5
        if self.transient.pop(mid, 0):
            try:
                await self.bus.delete(f"{self.stream}:transient:{mid}")
            except Exception:
                pass
        if fresh:
            self.cp = Checkpoint(epoch=m.epoch, seq=m.seq, produced_at=m.produced_at, last_id=mid)
            if self.save_cp:
                await self.save_cp(self.kind, self.cp)
        return True

    async def poll(self, count: int = 10, block_ms: int = 1000) -> int:
        """One round: own pending (once after start), reclaimed entries (periodically), then new entries. After a
        transient (database / network) failure the consumer reads nothing until its back-off has passed."""
        if time.monotonic() < self.outage_until:
            return 0
        await self.start()
        n = 0
        if not self._recovered:
            pend = await self.bus.read_pending(self.stream, GROUP, self.consumer, count=1000)
            self._recovered = True
            if pend:
                d = await self.bus.deliveries(self.stream, GROUP, [i for i, _ in pend])
                for mid, f in pend:
                    self.stats["recovered"] += 1
                    n += await self._one(mid, f, d.get(mid, 1))
        if time.monotonic() - self._last_claim > max(1.0, self.claim_idle_ms / 4000):
            self._last_claim = time.monotonic()
            got = await self.bus.claim(self.stream, GROUP, self.consumer, self.claim_idle_ms, count)
            if got:
                d = await self.bus.deliveries(self.stream, GROUP, [i for i, _ in got])
                for mid, f in got:
                    self.stats["claimed"] += 1
                    n += await self._one(mid, f, d.get(mid, 1))
        new = await self.bus.read_new(self.stream, GROUP, self.consumer, count=count, block_ms=block_ms)
        for mid, f in new:
            n += await self._one(mid, f, 1)
        await self._report_trimmed()
        return n

    async def _report_trimmed(self) -> None:
        """Entries deleted from the stream (MAXLEN trim) while still pending: lost, and reported as such."""
        pop = getattr(self.bus, "pop_trimmed", None)
        gone = pop(self.stream) if pop else []
        if not gone:
            return
        self.stats["lost_messages"] += len(gone)
        self.stats["gaps"] += 1
        if self.on_gap:
            await self.on_gap("transport_gap", {"stream": self.kind, "messages": len(gone),
                                                "trimmed_while_pending": gone[:20]})

    async def backlog(self) -> int:
        return await self.bus.xlen(self.stream)

    async def oldest_age_s(self, now_ms: int | None = None) -> float:
        """Age of the oldest unprocessed entry (0 when the stream is empty)."""
        t = await self.bus.oldest_ms(self.stream)
        if t is None:
            return 0.0
        return max(0.0, ((now_ms if now_ms is not None else int(time.time() * 1000)) - t) / 1000)


def is_transient(e: BaseException) -> bool:
    """An infrastructure failure (database or network down, timeout), as opposed to a bad message."""
    if isinstance(e, (ConnectionError, TimeoutError, OSError)):
        return True
    try:
        from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
        from sqlalchemy.exc import TimeoutError as PoolTimeout
    except Exception:  # pragma: no cover
        return False
    if isinstance(e, (InterfaceError, PoolTimeout)):
        return True
    if isinstance(e, DBAPIError) and getattr(e, "connection_invalidated", False):
        return True
    if isinstance(e, OperationalError):
        # connection / availability problems only: "no such table" or a bad statement is not transient
        msg = str(getattr(e, "orig", e)).lower()
        return any(w in msg for w in ("connect", "connection", "terminat", "shutdown", "timeout", "timed out",
                                      "database is locked", "server closed", "could not", "unavailable"))
    return type(e).__name__ in ("ConnectionDoesNotExistError", "CannotConnectNowError", "ConnectionFailureError",
                                "TooManyConnectionsError", "AdminShutdownError")
