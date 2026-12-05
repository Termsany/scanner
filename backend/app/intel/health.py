"""Operational health gates for research (Phase 9).

`evaluate(metrics)` is pure: each check gets OK / WARN / FAIL / UNKNOWN and an action that applies to RESEARCH
ONLY: none, throttle or pause. In the worker both postpone the research engine passes (consumption of the bounded
hand-over streams continues, so nothing is dropped silently); "pause" is reported separately because it marks a
condition an operator must look at (the scanner itself slowing, or the database near its budget). Nothing here can pause the scanner, the paper engines or live trading, or change a strategy:
the worker turns a gate into its own throttle reason, records it (`research_throttled` data-quality row), and
that is all. Unknown is reported as unknown, never as healthy.

`collect(...)` gathers the metrics the research worker may read with its least-privilege role: scanner cycle
times (scanner_runs), research stream depth and age, research DB latency and size, provider errors and rate
limits, capture and stream gaps, tick coverage, missing security data, quote availability, the outcome backlog,
and the worker's own CPU and memory. Event-loop lag of the scanner process is not visible from the worker: it is
reported by the scanner itself (UNKNOWN here).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any


@dataclass(frozen=True)
class Thresholds:
    # check: (warn, fail) ; higher is worse unless noted
    scanner_cycle_p95_s: tuple[float, float] = (45.0, 90.0)       # one scan cycle (60 s interval)
    scanner_error_rate: tuple[float, float] = (0.10, 0.30)
    worker_heartbeat_age_s: tuple[float, float] = (40.0, 120.0)
    queue_depth: tuple[float, float] = (500.0, 1500.0)
    queue_oldest_age_s: tuple[float, float] = (120.0, 600.0)
    db_latency_ms: tuple[float, float] = (100.0, 250.0)
    provider_errors_15m: tuple[float, float] = (20.0, 100.0)
    rate_limited_15m: tuple[float, float] = (5.0, 30.0)
    capture_gaps_1h: tuple[float, float] = (3.0, 10.0)
    tick_coverage: tuple[float, float] = (0.9, 0.6)               # share covered; LOWER is worse
    missing_security_share: tuple[float, float] = (0.3, 0.6)
    quote_unavailable_share: tuple[float, float] = (0.3, 0.7)
    outcome_backlog: tuple[float, float] = (200.0, 1000.0)       # outcomes past due and not measured
    db_size_gb: tuple[float, float] = (20.0, 40.0)
    worker_rss_mb: tuple[float, float] = (512.0, 700.0)
    worker_cpu_share: tuple[float, float] = (0.8, 0.95)           # of its quota (or one core)
    # the scanner's research publisher, from its own metrics (app.intel.bus.Publisher.metrics), not a benchmark
    publisher_metrics_age_s: tuple[float, float] = (60.0, 180.0)  # stopped reporting
    publisher_handover_p99_us: tuple[float, float] = (500.0, 5_000.0)   # the scanner's side of the hand-over
    publisher_queue_oldest_ms: tuple[float, float] = (2_000.0, 15_000.0)
    publisher_drop_share: tuple[float, float] = (0.01, 0.05)     # dropped / submitted over the last minute
    stream_gaps_1h: tuple[float, float] = (1.0, 5.0)             # sequence gaps seen by the worker
    research_throttled_1h: tuple[float, float] = (10.0, 40.0)     # throttle notes (at most one a minute)


# What a FAIL does (research only). A WARN never acts; it is shown.
ACTIONS = {"scanner_cycle_p95_s": "pause", "scanner_error_rate": "throttle", "worker_heartbeat_age_s": "none",
           "queue_depth": "throttle", "queue_oldest_age_s": "throttle", "db_latency_ms": "throttle",
           "provider_errors_15m": "throttle", "rate_limited_15m": "throttle", "capture_gaps_1h": "none",
           "tick_coverage": "none", "missing_security_share": "none", "quote_unavailable_share": "none",
           "outcome_backlog": "none", "db_size_gb": "pause", "worker_rss_mb": "throttle",
           "worker_cpu_share": "none",
           # alerts only: a publisher problem is the scanner's side; research never throttles the scanner
           "publisher_metrics_age_s": "none", "publisher_handover_p99_us": "none",
           "publisher_queue_oldest_ms": "none", "publisher_drop_share": "none", "stream_gaps_1h": "none",
           "research_throttled_1h": "none"}
LOWER_IS_WORSE = {"tick_coverage"}


def _grade(name: str, v: float | None, warn: float, fail: float) -> str:
    if v is None:
        return "UNKNOWN"
    if name in LOWER_IS_WORSE:
        return "FAIL" if v < fail else "WARN" if v < warn else "OK"
    return "FAIL" if v > fail else "WARN" if v > warn else "OK"


def evaluate(metrics: dict[str, float | None], th: Thresholds = Thresholds()) -> dict[str, Any]:
    checks = {}
    for name, (warn, fail) in asdict(th).items():
        v = metrics.get(name)
        st = _grade(name, v, warn, fail)
        checks[name] = {"value": v, "status": st, "warn": warn, "fail": fail,
                        "action": ACTIONS.get(name, "none") if st == "FAIL" else "none"}
    acts = [c["action"] for c in checks.values()]
    action = "pause" if "pause" in acts else "throttle" if "throttle" in acts else "none"
    worst = "FAIL" if any(c["status"] == "FAIL" for c in checks.values()) else \
        "WARN" if any(c["status"] == "WARN" for c in checks.values()) else "OK"
    return {"status": worst, "research_action": action, "checks": checks,
            "reasons": [f"{k} {c['value']} > {c['fail']}" if k not in LOWER_IS_WORSE else f"{k} {c['value']} < {c['fail']}"
                        for k, c in checks.items() if c["action"] != "none"],
            "unknown": sorted(k for k, c in checks.items() if c["status"] == "UNKNOWN"),
            "scope": "research only: never pauses scanning, paper or live trading"}


def _p95(xs: list[float]) -> float | None:
    if not xs:
        return None
    s = sorted(xs)
    return round(s[min(len(s) - 1, int(len(s) * 0.95))], 3)


async def collect(session: Any, *, now: datetime | None = None, worker_status: dict[str, Any] | None = None,
                  queue: dict[str, Any] | None = None) -> dict[str, float | None]:
    """Metrics for `evaluate`. Every query is bounded in time; a failing query leaves the metric unknown."""
    from sqlalchemy import func, select, text

    from app.intel.models import DataQualityEvent

    now = now or datetime.now(timezone.utc)
    m: dict[str, float | None] = {}

    async def safe(coro):
        try:
            return await coro
        except Exception:
            try:
                await session.rollback()
            except Exception:
                pass
            return None

    async def scanner():
        from app.models import ScannerRun

        rows = (await session.execute(select(ScannerRun.started_at, ScannerRun.finished_at, ScannerRun.ok).where(
            ScannerRun.started_at >= now - timedelta(minutes=15)))).all()
        d = [(f - s).total_seconds() for s, f, _ in rows if f is not None and s is not None]
        m["scanner_cycle_p95_s"] = _p95(d)
        m["scanner_error_rate"] = round(sum(1 for *_, ok in rows if not ok) / len(rows), 3) if rows else None
    await safe(scanner())

    async def dq():
        rows = dict((await session.execute(select(DataQualityEvent.kind, func.coalesce(func.sum(DataQualityEvent.count), 0))
                                           .where(DataQualityEvent.observed_at >= now - timedelta(hours=1))
                                           .group_by(DataQualityEvent.kind))).all())
        r15 = dict((await session.execute(select(DataQualityEvent.kind, func.coalesce(func.sum(DataQualityEvent.count), 0))
                                          .where(DataQualityEvent.observed_at >= now - timedelta(minutes=15))
                                          .group_by(DataQualityEvent.kind))).all())
        m["provider_errors_15m"] = float(r15.get("provider_error", 0))
        m["rate_limited_15m"] = float(r15.get("rate_limited", 0))
        m["capture_gaps_1h"] = float(sum(rows.get(k, 0) for k in ("coverage_gap", "transport_gap", "capture_dropped",
                                                                  "producer_dropped")))
        m["stream_gaps_1h"] = float(rows.get("transport_gap", 0))
        m["research_throttled_1h"] = float(rows.get("research_throttled", 0))
    await safe(dq())

    async def db():
        import time

        t = time.perf_counter()
        await session.execute(text("SELECT 1"))
        m["db_latency_ms"] = round((time.perf_counter() - t) * 1000, 2)
        if session.bind is not None and session.bind.dialect.name == "postgresql":
            m["db_size_gb"] = round(int((await session.execute(text(
                "SELECT pg_database_size(current_database())"))).scalar()) / 1e9, 3)
    await safe(db())

    async def outcomes():
        from app.intel.models import IntelSignalOutcome as SignalOutcome
        from app.intel.models import SignalEvent

        # an event older than 25 h without a COMPLETE 24 h outcome is overdue
        q = select(func.count()).select_from(SignalEvent).where(
            SignalEvent.signal_time < now - timedelta(hours=25), SignalEvent.signal_time >= now - timedelta(days=8),
            ~select(SignalOutcome.id).where(SignalOutcome.signal_event_id == SignalEvent.id, SignalOutcome.horizon == "24h",
                                            SignalOutcome.status == "COMPLETE").exists())
        m["outcome_backlog"] = float((await session.execute(q)).scalar() or 0)
    await safe(outcomes())

    async def security():
        from app.intel.models import FeatureSnapshot

        rows = (await session.execute(select(FeatureSnapshot.features).where(
            FeatureSnapshot.observed_at >= now - timedelta(hours=1)).limit(2000))).scalars().all()
        if rows:
            miss = sum(1 for f in rows if (f or {}).get("security_providers") is None)
            m["missing_security_share"] = round(miss / len(rows), 3)
    await safe(security())

    async def ticks():
        from app.intel.early.models import EdStreamGap

        gaps = (await session.execute(select(EdStreamGap.started_at, EdStreamGap.ended_at).where(
            EdStreamGap.started_at >= now - timedelta(hours=1)))).all()
        lost = sum(((e or now) - s).total_seconds() for s, e in gaps if s is not None)
        m["tick_coverage"] = round(max(0.0, 1 - lost / 3600), 3)
    await safe(ticks())

    ws = worker_status or {}
    if ws.get("at") is not None:
        m["worker_heartbeat_age_s"] = round(now.timestamp() - float(ws["at"]), 1)
    m["worker_rss_mb"] = ws.get("rss_mb")
    q = queue or {}
    m["queue_depth"] = float(sum(v for v in (q.get("depth") or {}).values() if v and v > 0)) if q.get("depth") is not None else None
    m["queue_oldest_age_s"] = q.get("oldest_age_s")
    qs = q.get("quotes") or {}
    asked = sum(qs.get(k, 0) for k in ("ok", "no_route", "unavailable", "budget", "breaker_open"))
    m["quote_unavailable_share"] = round(sum(qs.get(k, 0) for k in ("unavailable", "breaker_open")) / asked, 3) \
        if asked else None
    m["worker_cpu_share"] = q.get("cpu_share")
    pub = q.get("publisher")
    if pub is not None:
        if pub.get("missing"):
            m["publisher_metrics_age_s"] = 1e9            # expected but absent: the producer is not reporting
        else:
            m["publisher_metrics_age_s"] = pub.get("age_s")
            m["publisher_handover_p99_us"] = (pub.get("handover_us") or {}).get("p99")
            m["publisher_queue_oldest_ms"] = (pub.get("queue") or {}).get("oldest_age_ms")
            m["publisher_drop_share"] = (pub.get("window") or {}).get("drop_share")
    return m
