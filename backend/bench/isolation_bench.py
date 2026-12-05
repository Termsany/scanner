"""Synthetic benchmark: research on the scanner's event loop vs research in its own process (Phase 7).

    python -m bench.isolation_bench --db postgresql+asyncpg://... --redis redis://... [--out file.json]

NOT a production measurement. The database is WIPED (use a throw-away one). Identical workload in both modes:
10 synthetic scanner-cycle captures (300 candidates, 200 with market data, 120 scored) written to the research
tables, then one Smart Money engine pass over 30 seeded wallets.

  inprocess  the Phase 5/6 arrangement: the writes and the SM pass run on the scanner's event loop (research pool,
             pacing, CPU offloaded to a helper process; INTEL_OFFLOAD as set)
  isolated   the Phase 7 arrangement: the scanner only submits each capture to the research bus (Redis Streams);
             a separate research worker process (bench.isolation_worker -> app.intel.worker.ResearchWorker)
             consumes them and runs the SM pass

Measured on the scanner side: scanner cycle p50/p95/p99 idle and while research runs (a cycle = 8 indexed reads,
1 write, ~3 ms CPU), each ordinary query's latency, event-loop lag, capture hand-over latency, scanner process CPU
and memory, database I/O (PostgreSQL pg_stat_database), queue backlog; on the worker side: throughput, SM pass
time, CPU and memory; capture loss; and recovery after the worker is killed mid-stream.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import subprocess
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import func, select, text  # noqa: E402

from bench.intel_bench import cycle, fresh, pct, research_factory, seed_wallets  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.models import Chain  # noqa: E402
from tests.intel_helpers import T0  # noqa: E402

BACKEND = Path(__file__).resolve().parents[1]
N_CAPTURES = 10


def summ(xs):
    return {"n": len(xs), "p50": pct(xs, .5), "p95": pct(xs, .95), "p99": pct(xs, .99),
            "max": round(max(xs), 3) if xs else None}


def _rss_mb():
    try:
        import resource

        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
    except Exception:
        return None


def _cpu():
    t = os.times()
    return t.user + t.system


async def db_io(eng) -> dict | None:
    if eng.dialect.name != "postgresql":
        return None
    async with eng.connect() as c:
        r = (await c.execute(text(
            "select blks_read, blks_hit, tup_inserted, tup_updated, tup_fetched, xact_commit, "
            "coalesce(blk_read_time,0), coalesce(blk_write_time,0) from pg_stat_database "
            "where datname = current_database()"))).one()
    return dict(zip(("blks_read", "blks_hit", "tup_inserted", "tup_updated", "tup_fetched", "xact_commit",
                     "blk_read_ms", "blk_write_ms"), [float(x) for x in r]))


def _delta(a, b):
    if a is None or b is None:
        return None
    return {k: round(b[k] - a[k], 1) for k in a}


class Scanner:
    """The scanner-like workload, measured."""

    def __init__(self, sf, rng):
        self.sf = sf
        self.rng = rng
        self.errors = 0
        self.queries: dict[str, list[float]] = {"idle": [], "busy": []}
        self.lags: dict[str, list[float]] = {"idle": [], "busy": []}
        self.phase = "idle"
        self.stop = asyncio.Event()

    async def cycle(self) -> float:
        from app.models import Token

        t = time.perf_counter()
        try:
            async with self.sf() as s:
                for _ in range(8):
                    q = time.perf_counter()
                    await s.execute(select(Token.id).where(Token.chain == Chain.solana,
                                                           Token.address == f"Seed{self.rng.randrange(400):040d}"))
                    self.queries[self.phase].append((time.perf_counter() - q) * 1000)
                s.add(Token(chain=Chain.solana, address=f"Scan{self.rng.random():.12f}"[:44], symbol="S"))
                await s.commit()
        except Exception:
            self.errors += 1
        x = 0.0
        for k in range(30_000):
            x += k * 0.5
        return (time.perf_counter() - t) * 1000

    async def lag_monitor(self):
        while not self.stop.is_set():
            t = time.perf_counter()
            await asyncio.sleep(0.01)
            self.lags[self.phase].append(max(0.0, (time.perf_counter() - t) * 1000 - 10))


async def prepare(url: str, rng):
    from app.models import Token

    eng, sf = await fresh(url)
    ieng, isf, _ = research_factory(url)
    await seed_wallets(isf, wallets=30, trades=30)
    async with sf() as s:
        for i in range(400):
            s.add(Token(chain=Chain.solana, address=f"Seed{i:040d}", symbol="S"))
        await s.commit()
    from app.intel.capture import write_capture

    for i in range(10):                       # snapshots for the SM token-score step
        async with isf() as s:
            await write_capture(s, cycle(500 + i, rng), research_min_score=50, negative_rate=0.05)
            await s.commit()
    return eng, sf, ieng, isf


async def run_inprocess(url: str, rng) -> dict:
    from app.intel.capture import write_capture
    from app.intel.pace import configure
    from app.intel.sm.engine import SmartMoneyEngine

    st = get_settings().model_copy(update={"intel_sm_enabled": True})
    configure(st)
    eng, sf, ieng, isf = await prepare(url, rng)
    caps = [cycle(1000 + i, rng) for i in range(N_CAPTURES)]
    sc = Scanner(sf, rng)
    mon = asyncio.create_task(sc.lag_monitor())
    idle = [await sc.cycle() for _ in range(80)]
    sc.phase = "busy"
    done = asyncio.Event()
    io0, cpu0 = await db_io(eng), _cpu()
    hand: list[float] = []

    async def research():
        try:
            t = time.perf_counter()
            for cap in caps:
                h = time.perf_counter()
                # the in-process hand-over is the task creation; the write then runs on this loop
                task = asyncio.ensure_future(_write(isf, cap, write_capture))
                hand.append((time.perf_counter() - h) * 1e6)
                await task
            cap_s = time.perf_counter() - t
            t = time.perf_counter()
            await SmartMoneyEngine(st, isf).run_once(T0 + timedelta(days=5))
            return cap_s, time.perf_counter() - t
        finally:
            done.set()

    async def busy():
        out = []
        while not done.is_set() or len(out) < 80:
            out.append(await sc.cycle())
        return out

    (cap_s, sm_s), busy_c = await asyncio.gather(research(), busy())
    io1, cpu1 = await db_io(eng), _cpu()
    sc.stop.set()
    await mon
    async with isf() as s:
        cycles = int((await s.execute(text("select count(distinct cycle_id) from intel_candidate_observations")
                      )).scalar())
    await eng.dispose()
    await ieng.dispose()
    return _result("inprocess", idle, busy_c, sc, hand, cap_s, sm_s, io0, io1, cpu1 - cpu0,
                   {"captures_written": cycles - 10, "captures_submitted": N_CAPTURES})


async def _write(isf, cap, write_capture):
    async with isf() as s:
        await write_capture(s, cap, research_min_score=50, negative_rate=0.05)
        await s.commit()


def _result(mode, idle, busy, sc, hand, cap_s, sm_s, io0, io1, cpu_s, extra):
    p95i, p95b = pct(idle, .95), pct(busy, .95)
    qi, qb = pct(sc.queries["idle"], .95), pct(sc.queries["busy"], .95)
    return {"mode": mode, "scanner_cycle_ms_idle": summ(idle), "scanner_cycle_ms_with_research": summ(busy),
            "scanner_cycle_p95_degradation_pct": round((p95b / p95i - 1) * 100, 1) if p95i else None,
            "query_ms_idle": summ(sc.queries["idle"]), "query_ms_with_research": summ(sc.queries["busy"]),
            "query_p95_ratio_to_idle": round(qb / qi, 2) if qi else None,
            "event_loop_lag_ms_idle": summ(sc.lags["idle"]), "event_loop_lag_ms_with_research": summ(sc.lags["busy"]),
            "handover_us": summ(hand), "scanner_errors": sc.errors,
            "captures_s": round(cap_s, 3) if cap_s is not None else None,
            "sm_pass_s": round(sm_s, 3) if sm_s is not None else None,
            "scanner_process_cpu_s_during_research": round(cpu_s, 2), "scanner_rss_mb": _rss_mb(),
            "db_io_during_research": _delta(io0, io1), **extra}


def _spawn(url: str, redis: str, prefix: str, out: str, *, expect: int, sm: bool, crash_after: int | None = None,
           ready_key: str | None = None, profile: str = "full") -> subprocess.Popen:
    args = [sys.executable, "-m", "bench.isolation_worker", "--db", url, "--redis", redis, "--prefix", prefix,
            "--expect", str(expect), "--out", out, "--profile", profile]
    if sm:
        args.append("--sm")
    if crash_after is not None:
        args += ["--crash-after", str(crash_after)]
    if ready_key:
        args += ["--ready-key", ready_key]
    env = {k: v for k, v in os.environ.items() if "PRIVATE_KEY" not in k and "ENCRYPTION_KEY" not in k}
    env["INTEL_OFFLOAD"] = "inline"
    return subprocess.Popen(args, cwd=BACKEND, env=env)


PUBLISHER_METRICS_S = 1.0     # set by --publisher-metrics-s


async def run_isolated(url: str, redis: str, rng, profile: str = "full", with_recovery: bool = True) -> dict:
    from app.intel.bus import Publisher, RedisBus
    from app.intel.capture import RemoteCapture

    eng, sf, ieng, isf = await prepare(url, rng)
    await ieng.dispose()
    caps = [cycle(1000 + i, rng) for i in range(N_CAPTURES)]
    prefix = f"bench{os.getpid()}"
    bus = RedisBus(redis)
    await bus.delete(f"{prefix}:capture", f"{prefix}:tap", f"{prefix}:dlq", f"{prefix}:ready", f"{prefix}:done")
    st = get_settings().model_copy(update={"intel_capture_enabled": True, "intel_bus_prefix": prefix,
                                           "intel_capture_every_n_cycles": 1})
    pub = Publisher(bus, st)
    rc = RemoteCapture(st, pub)
    pub_task = asyncio.create_task(pub.run_forever())
    # publisher metrics on, as in the scanner since Stage B prep (report_forever); every report is timed
    reports: list[tuple[float, bool]] = []
    rep_task = None
    if PUBLISHER_METRICS_S > 0:
        pub.s = pub.s.model_copy(update={"intel_publisher_metrics_s": PUBLISHER_METRICS_S})
        real_report = pub.report_once

        async def timed_report() -> bool:
            t = time.perf_counter()
            ok = await real_report()
            reports.append(((time.perf_counter() - t) * 1000, ok))
            return ok
        pub.report_once = timed_report
        rep_task = asyncio.create_task(pub.report_forever())
    out = os.path.join(tempfile.mkdtemp(), "worker.json")
    proc = _spawn(url, redis, prefix, out, expect=N_CAPTURES, sm=True, ready_key=f"{prefix}:ready", profile=profile)
    t0 = time.time()
    while await bus.get(f"{prefix}:ready") is None:     # the worker is running (and idle) before measuring
        if time.time() - t0 > 120 or proc.poll() is not None:
            raise RuntimeError("research worker did not start")
        await asyncio.sleep(0.2)
    sc = Scanner(sf, rng)
    mon = asyncio.create_task(sc.lag_monitor())
    idle = [await sc.cycle() for _ in range(80)]
    sc.phase = "busy"
    io0, cpu0 = await db_io(eng), _cpu()
    backlog: list[int] = []
    t_start = time.perf_counter()
    hand = []
    for cap in caps:
        h = time.perf_counter()
        rc.submit(cap)                    # the whole scanner-side hand-over
        hand.append((time.perf_counter() - h) * 1e6)
    busy = []
    last_poll = 0.0
    while True:
        busy.append(await sc.cycle())
        if time.perf_counter() - last_poll > 0.25:
            last_poll = time.perf_counter()
            backlog.append(await bus.xlen(f"{prefix}:capture"))
            if await bus.get(f"{prefix}:done") is not None and len(busy) >= 80:
                break
            if proc.poll() is not None and await bus.get(f"{prefix}:done") is None:
                raise RuntimeError(f"research worker exited with {proc.returncode}")
    wall = time.perf_counter() - t_start
    io1, cpu1 = await db_io(eng), _cpu()
    sc.stop.set()
    await mon
    proc.wait(timeout=60)
    w = json.loads(Path(out).read_text(encoding="utf-8"))
    pub_task.cancel()
    pm: dict = {"interval_s": PUBLISHER_METRICS_S, "on": rep_task is not None}
    if rep_task is not None:
        rep_task.cancel()
        ms = sorted(r[0] for r in reports)
        pm.update({"reports": len(reports), "written": sum(1 for r in reports if r[1]),
                   "report_ms_p50": round(ms[len(ms) // 2], 3) if ms else None,
                   "report_ms_max": round(ms[-1], 3) if ms else None,
                   "key_present": await bus.get(f"{prefix}:publisher:metrics") is not None})
        await bus.delete(f"{prefix}:publisher:metrics")
    res = _result("isolated", idle, busy, sc, hand, w.get("captures_s"), w.get("sm_pass_s"), io0, io1, cpu1 - cpu0,
                  {"captures_written": w.get("cycles_in_db", 0) - 10, "captures_submitted": N_CAPTURES,
                   "publisher": pub.snapshot(), "max_backlog": max(backlog) if backlog else 0,
                   "worker": w, "research_wall_s": round(wall, 2), "profile": profile,
                   "publisher_metrics": pm})
    if with_recovery:
        res["recovery"] = await recovery(url, redis, isf, rng, bus)
    await bus.delete(f"{prefix}:capture", f"{prefix}:tap", f"{prefix}:dlq", f"{prefix}:ready", f"{prefix}:done")
    await bus.close()
    await eng.dispose()
    return res


async def recovery(url: str, redis: str, isf, rng, bus) -> dict:
    """Kill the worker mid-stream (one message read and not acknowledged), start a new one, measure how long the
    backlog takes to drain and check that every capture is in the database exactly once."""
    from app.intel.bus import Publisher
    from app.intel.capture import RemoteCapture

    prefix = f"rec{os.getpid()}"
    await bus.delete(f"{prefix}:capture", f"{prefix}:done", f"{prefix}:dlq")
    st = get_settings().model_copy(update={"intel_capture_enabled": True, "intel_bus_prefix": prefix,
                                           "intel_capture_every_n_cycles": 1})
    pub = Publisher(bus, st)
    rc = RemoteCapture(st, pub)
    caps = [cycle(3000 + i, rng) for i in range(N_CAPTURES)]
    for c in caps:
        rc.submit(c)
    await pub.flush()
    out1 = os.path.join(tempfile.mkdtemp(), "w1.json")
    p1 = _spawn(url, redis, prefix, out1, expect=N_CAPTURES, sm=False, crash_after=3)
    p1.wait(timeout=300)
    backlog_after_crash = await bus.xlen(f"{prefix}:capture")
    t = time.perf_counter()
    out2 = os.path.join(tempfile.mkdtemp(), "w2.json")
    p2 = _spawn(url, redis, prefix, out2, expect=N_CAPTURES - 3, sm=False)
    p2.wait(timeout=300)
    drain_s = time.perf_counter() - t
    w2 = json.loads(Path(out2).read_text(encoding="utf-8"))
    ids = [c.cycle_id for c in caps]
    async with isf() as s:
        got = (await s.execute(text(
            "select cycle_id, count(*) from intel_candidate_observations where cycle_id in :ids group by cycle_id")
            .bindparams(__import__("sqlalchemy").bindparam("ids", expanding=True)), {"ids": ids})).all()
    per = {c: n for c, n in got}
    await bus.delete(f"{prefix}:capture", f"{prefix}:done", f"{prefix}:dlq")
    return {"worker_exit_code_after_crash": p1.returncode, "backlog_after_crash": backlog_after_crash,
            "recovered_pending": w2.get("recovered"), "restart_to_drained_s": round(drain_s, 2),
            "captures_in_db": len(per), "captures_submitted": N_CAPTURES,
            "observations_per_capture": sorted(set(per.values())),
            # each synthetic cycle has 300 candidates: exactly once means 300 rows for every cycle, none missing
            "exactly_once": len(per) == N_CAPTURES and set(per.values()) == {300}}


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=None)
    ap.add_argument("--redis", default=os.environ.get("TEST_REDIS_URL"))
    ap.add_argument("--out", default=None)
    ap.add_argument("--mode", default="both", choices=["both", "inprocess", "isolated"])
    ap.add_argument("--publisher-metrics-s", type=float, default=1.0,
                    help="isolated mode: Publisher.report_forever interval (production 15 s; 1 s = 15x as often, "
                         "the conservative case); 0 turns publisher metrics off")
    ap.add_argument("--profiles", default="full",
                    help="comma-separated research worker profiles to run isolated (app/intel/resources.py)")
    a = ap.parse_args()
    global PUBLISHER_METRICS_S
    PUBLISHER_METRICS_S = max(0.0, a.publisher_metrics_s)
    url = a.db or "sqlite+aiosqlite:///" + os.path.join(tempfile.mkdtemp(), "bench.db").replace("\\", "/")
    out = {"synthetic": True, "note": "synthetic workload on this machine; not a production measurement",
           "db": url.split("://")[0], "python": sys.version.split()[0],
           "intel_offload": os.environ.get("INTEL_OFFLOAD", "process")}
    if a.mode in ("both", "inprocess"):
        out["inprocess"] = await run_inprocess(url, random.Random(42))
    if a.mode in ("both", "isolated"):
        if not a.redis:
            out["isolated"] = {"skipped": "needs --redis (the research bus)"}
        else:
            profiles = [p.strip() for p in a.profiles.split(",") if p.strip()]
            out["isolated"] = await run_isolated(url, a.redis, random.Random(42), profiles[0])
            out["host"] = {"cpus": os.cpu_count(), "usable_cpus": len(os.sched_getaffinity(0))
                           if hasattr(os, "sched_getaffinity") else None, "platform": sys.platform}
            # every profile on the identical synthetic workload (same seed), one after another
            out["profiles"] = {profiles[0]: out["isolated"]}
            for p in profiles[1:]:
                out["profiles"][p] = await run_isolated(url, a.redis, random.Random(42), p, with_recovery=False)
    txt = json.dumps(out, indent=1, default=str)
    print(txt)
    if a.out:
        Path(a.out).write_text(txt, encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
