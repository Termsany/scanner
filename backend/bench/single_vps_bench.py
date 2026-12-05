"""Synthetic single-VPS benchmark: the scanner next to the isolated research stack (SINGLE_VPS_PERFORMANCE_REPORT.md).

    python -m bench.single_vps_bench --scanner-db URL --research-db URL --scanner-redis URL --research-redis URL \
        [--profile minimal|balanced] [--blocks 6] [--cycles 80] [--capture-interval-s 0.5] [--cpus 0,1] [--out f.json]

NOT a production measurement. Both databases are WIPED (use throw-away ones). The arrangement is the single-VPS
design: the scanner and its PostgreSQL / Redis on one side; the research worker with its OWN PostgreSQL and Redis on
the other, fed by the one-way relay (app.intel.relay) in its own process. `--cpus 0,1` pins this process and its
children to two cores, emulating the 2-vCPU host (CI also pins both PostgreSQL containers to the same two cores).

Method (repeated measurement, never a single run): `--blocks` interleaved pairs of segments, each `--cycles` scanner
cycles long: A = research idle (worker running, backlog drained), B = research busy (captures submitted every
`--capture-interval-s`; at 0.25 s that is about 240x production's full-capture rate of one a minute). Interleaving puts both arms under
the same runner drift; the per-block p95 ratio and the pooled p95 are both reported. The acceptance targets are not
changed here (bench/compare_single_vps.py): scanner p95 degradation <= 5 %, hand-over p95 < 1 ms, query p95 <= 2x,
no silent loss, bounded queues, no worker restart or OOM.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text  # noqa: E402

from bench.intel_bench import cycle, fresh, pct  # noqa: E402
from bench.isolation_bench import Scanner, db_io, summ  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.models import Chain  # noqa: E402

BACKEND = Path(__file__).resolve().parents[1]
WORKER_PROFILE = {"minimal": "lean", "balanced": "balanced", "extended": "balanced"}


def _env() -> dict:
    env = {k: v for k, v in os.environ.items() if "PRIVATE_KEY" not in k and "ENCRYPTION_KEY" not in k}
    env["INTEL_OFFLOAD"] = "inline"
    return env


def spawn_worker(research_db: str, research_redis: str, prefix: str, expect: int, profile: str, out: str) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-m", "bench.isolation_worker", "--db", research_db, "--redis",
                             research_redis, "--prefix", prefix, "--expect", str(expect), "--out", out,
                             "--profile", WORKER_PROFILE[profile], "--ready-key", f"{prefix}:ready"],
                            cwd=BACKEND, env=_env())


def spawn_relay(scanner_redis: str, research_redis: str, prefix: str) -> subprocess.Popen:
    env = _env()
    env.update({"RELAY_SOURCE_REDIS_URL": scanner_redis, "REDIS_URL": research_redis, "INTEL_BUS_PREFIX": prefix,
                "INTEL_RELAY_MAX_BACKLOG_CAPTURE": "200", "LOG_LEVEL": "WARNING"})
    for k in ("REDIS_USERNAME", "REDIS_PASSWORD_FILE"):
        env.pop(k, None)
    return subprocess.Popen([sys.executable, "-m", "app.intel.relay"], cwd=BACKEND, env=env)


async def run(a) -> dict:
    from app.intel.bus import Publisher, RedisBus
    from app.intel.capture import RemoteCapture
    from app.models import Token

    rng = random.Random(42)
    eng, sf = await fresh(a.scanner_db)
    reng, _ = await fresh(a.research_db)
    await reng.dispose()
    async with sf() as s:
        for i in range(400):
            s.add(Token(chain=Chain.solana, address=f"Seed{i:040d}", symbol="S"))
        await s.commit()
    prefix = f"svps{os.getpid()}"
    sbus, rbus = RedisBus(a.scanner_redis), RedisBus(a.research_redis)
    for b in (sbus, rbus):
        await b.delete(f"{prefix}:capture", f"{prefix}:tap", f"{prefix}:dlq", f"{prefix}:ready", f"{prefix}:done",
                       f"{prefix}:publisher:metrics")
    per_block = max(1, int(a.cycles * 0.012 / a.capture_interval_s) + 1)   # ~ captures per busy segment
    expect = per_block * a.blocks
    out = os.path.join(tempfile.mkdtemp(), "worker.json")
    worker = spawn_worker(a.research_db, a.research_redis, prefix, expect, a.profile, out)
    relay = spawn_relay(a.scanner_redis, a.research_redis, prefix)
    t0 = time.time()
    while await rbus.get(f"{prefix}:ready") is None:
        if time.time() - t0 > 120 or worker.poll() is not None:
            raise RuntimeError("research worker did not start")
        await asyncio.sleep(0.2)
    st = get_settings().model_copy(update={"intel_capture_enabled": True, "intel_bus_prefix": prefix,
                                           "intel_capture_every_n_cycles": 1, "intel_bus_max_backlog": 200,
                                           "intel_publisher_metrics_s": 15.0})
    pub = Publisher(sbus, st)
    rc = RemoteCapture(st, pub)
    # built before measuring: in production the scanner already holds the cycle's data; what it pays is the
    # hand-over (submit) and the publisher task's encode + XADD on its loop, both inside the measurement
    caps = [cycle(5000 + i, rng) for i in range(expect)]
    pub_task = asyncio.create_task(pub.run_forever())
    sc = Scanner(sf, rng)
    mon = asyncio.create_task(sc.lag_monitor())
    for _ in range(20):                       # warm-up, not measured
        await sc.cycle()
    blocks = []
    hand: list[float] = []
    submitted = 0
    backlog_max = 0
    io0 = await db_io(eng)
    for b in range(a.blocks):
        # A: idle. Wait until the research side has drained, so the idle arm really is idle.
        t = time.time()
        while (await rbus.xlen(f"{prefix}:capture")) or (await sbus.xlen(f"{prefix}:capture")):
            if time.time() - t > 120:
                break
            await asyncio.sleep(0.2)
        sc.phase = "idle"
        n_q0 = len(sc.queries["idle"])
        idle = [await sc.cycle() for _ in range(a.cycles)]
        qi = sc.queries["idle"][n_q0:]
        # B: research busy
        sc.phase = "busy"
        n_q1 = len(sc.queries["busy"])
        busy = []
        next_sub = time.perf_counter()
        last_poll = 0.0
        in_block = 0
        while len(busy) < a.cycles:
            if time.perf_counter() >= next_sub and in_block < per_block:
                in_block += 1
                h = time.perf_counter()
                rc.submit(caps[submitted])
                hand.append((time.perf_counter() - h) * 1e6)
                submitted += 1
                next_sub += a.capture_interval_s
            busy.append(await sc.cycle())
            if time.perf_counter() - last_poll > 0.5:
                last_poll = time.perf_counter()
                backlog_max = max(backlog_max, await rbus.xlen(f"{prefix}:capture") + await sbus.xlen(f"{prefix}:capture"))
        qb = sc.queries["busy"][n_q1:]
        p95i, p95b = pct(idle, .95), pct(busy, .95)
        blocks.append({"idle_p95": p95i, "busy_p95": p95b,
                       "degradation_pct": round((p95b / p95i - 1) * 100, 2) if p95i else None,
                       "query_p95_ratio": round(pct(qb, .95) / pct(qi, .95), 3) if qi and qb and pct(qi, .95) else None,
                       "idle": idle, "busy": busy})
    # make sure everything submitted arrives (or is accounted for as a drop)
    while submitted < expect:
        rc.submit(caps[submitted])
        submitted += 1
    await pub.flush()
    io1 = await db_io(eng)
    t = time.time()
    while worker.poll() is None and time.time() - t < 300:
        await asyncio.sleep(0.5)
    if worker.poll() is None:
        worker.kill()                       # reported: exit code != 0 and captures unaccounted
        worker.wait(timeout=30)
    sc.stop.set()
    await mon
    pub_task.cancel()
    relay.terminate()
    try:
        relay.wait(timeout=20)
    except subprocess.TimeoutExpired:
        relay.kill()
    w = json.loads(Path(out).read_text(encoding="utf-8")) if Path(out).exists() else {}
    from sqlalchemy.ext.asyncio import create_async_engine

    reng = create_async_engine(a.research_db)
    async with reng.connect() as c:
        written = int((await c.execute(text("select count(distinct cycle_id) from intel_candidate_observations"))).scalar())
        gaps = int((await c.execute(text(
            "select coalesce(sum(count), 0) from intel_data_quality_events where kind in "
            "('producer_dropped', 'transport_gap', 'capture_dropped', 'dead_letter')"))).scalar())
    await reng.dispose()
    await eng.dispose()
    drops = pub.stats["dropped_backlog"] + pub.stats["dropped_local_queue"] + pub.stats["dropped_error"]
    all_idle = [x for bl in blocks for x in bl["idle"]]
    all_busy = [x for bl in blocks for x in bl["busy"]]
    degs = [bl["degradation_pct"] for bl in blocks if bl["degradation_pct"] is not None]
    for bl in blocks:
        bl.pop("idle")
        bl.pop("busy")
    p95i, p95b = pct(all_idle, .95), pct(all_busy, .95)
    await sbus.close()
    await rbus.close()
    return {
        "synthetic": True, "note": "synthetic workload on this machine; not a production measurement",
        "profile": a.profile, "worker_profile": WORKER_PROFILE[a.profile], "blocks": blocks,
        "cycles_per_segment": a.cycles, "capture_interval_s": a.capture_interval_s,
        "scanner_cycle_ms_idle": summ(all_idle), "scanner_cycle_ms_with_research": summ(all_busy),
        "scanner_cycle_p95_degradation_pct_pooled": round((p95b / p95i - 1) * 100, 2) if p95i else None,
        "scanner_cycle_p95_degradation_pct_block_median": round(statistics.median(degs), 2) if degs else None,
        "query_p95_ratio_block_median": round(statistics.median(
            [bl["query_p95_ratio"] for bl in blocks if bl["query_p95_ratio"]]), 3),
        "handover_us": summ(hand), "event_loop_lag_ms_with_research": summ(sc.lags["busy"]),
        "scanner_errors": sc.errors, "scanner_db_io": {k: round(io1[k] - io0[k], 1) for k in io0} if io0 else None,
        "captures_submitted": submitted, "captures_written": written, "producer_drops": drops,
        "recorded_gaps": gaps, "unaccounted": submitted - written - drops,
        "max_backlog": backlog_max, "worker_exit_code": worker.returncode, "worker": w,
        "host": {"cpus": os.cpu_count(), "pinned": a.cpus or None, "platform": sys.platform},
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scanner-db", required=True)
    ap.add_argument("--research-db", required=True)
    ap.add_argument("--scanner-redis", required=True)
    ap.add_argument("--research-redis", required=True)
    ap.add_argument("--profile", default="minimal", choices=list(WORKER_PROFILE))
    ap.add_argument("--blocks", type=int, default=6)
    ap.add_argument("--cycles", type=int, default=200)
    ap.add_argument("--capture-interval-s", type=float, default=0.25)
    ap.add_argument("--cpus", default="", help="pin to these cores, e.g. 0,1 (Linux)")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()
    if a.cpus and hasattr(os, "sched_setaffinity"):
        os.sched_setaffinity(0, {int(x) for x in a.cpus.split(",")})      # children inherit it
    res = asyncio.run(run(a))
    txt = json.dumps(res, indent=1, default=str)
    print(txt)
    if a.out:
        Path(a.out).write_text(txt, encoding="utf-8")


if __name__ == "__main__":
    main()
