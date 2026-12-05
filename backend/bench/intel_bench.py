"""Synthetic benchmarks for the intel workloads (NOT production measurements).

    python -m bench.intel_bench [--db URL] [--cycles 60] [--out file.json]

Without --db a fresh SQLite file is used; with a PostgreSQL URL the database is WIPED (use a throw-away one).
Workload: synthetic scanner cycles (300 candidates from a pool of 1,500 recurring tokens, 200 with market data,
120 scored), synthetic tracked-wallet trades. Measures:
  1 in-cycle cost of the capture hand-over, capture on vs off (what the scanner itself pays)
  2 background capture write time per cycle (full and lean)
  3 storage growth per captured cycle for the default and lean profiles, and bytes per price point
  4 scanner-like DB latency (p50 / p95) with the intel workloads idle vs running
  5 one Smart Money engine pass
Every number depends on this machine and this synthetic data; production must be measured on staging.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
import tempfile
import time
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import func, select, text  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.intel.capture import CaptureDispatcher, CycleCapture, Scored, write_capture  # noqa: E402
from app.models import Base, Chain  # noqa: E402
from tests.intel_helpers import T0, metrics, scored, security  # noqa: E402

POOL = [f"Bench{i:037d}" for i in range(1500)]


def cycle(i: int, rng: random.Random) -> CycleCapture:
    t = T0 + timedelta(seconds=60 * i)
    picks = rng.sample(POOL, 300)
    cands = {(Chain.solana, a): {"dex_boost_latest"} for a in picks}
    with_m, sc, rej = {}, [], {}
    for j, a in enumerate(picks[:200]):
        m = metrics(a, liq=rng.choice([800.0, 20_000.0, 80_000.0, 400_000.0]), ch_h1=rng.uniform(-40, 80),
                    buys=rng.randint(5, 400), sells=rng.randint(5, 300), created=t - timedelta(minutes=rng.randint(5, 3000)))
        with_m[(Chain.solana, a)] = m
        if j < 120:
            sec = security(a, fetched=t - timedelta(minutes=rng.randint(1, 30))) if j % 3 else None
            sm, s = scored(m, sec, hits=("w1",) if j % 17 == 0 else ())
            sc.append(Scored(m, sec, sm, s, signal_id=(i * 1000 + j) if s.total >= 80 and j % 9 == 0 else None,
                             reason=None if s.total >= 75 else "below_threshold"))
        else:
            rej[(Chain.solana, a)] = "low_liquidity"
    return CycleCapture(cycle_id=t.isoformat(), observed_at=t, candidates=cands, with_market=with_m, rejected=rej,
                        scored=sc)


async def size_bytes(eng) -> int:
    async with eng.connect() as c:
        if eng.dialect.name == "postgresql":
            return int((await c.execute(text(
                "select coalesce(sum(pg_total_relation_size(quote_ident(tablename))),0) from pg_tables "
                "where schemaname='public' and tablename like 'intel_%'"))).scalar())
        pc = (await c.execute(text("pragma page_count"))).scalar()
        ps = (await c.execute(text("pragma page_size"))).scalar()
        fl = (await c.execute(text("pragma freelist_count"))).scalar()
        return int((pc - fl) * ps)


async def fresh(url: str):
    eng = create_async_engine(url, pool_size=10, max_overflow=5) if url.startswith("postgresql") else \
        create_async_engine(url, connect_args={"timeout": 30})   # SQLite: wait on the single writer lock
    async with eng.begin() as c:
        await c.run_sync(Base.metadata.drop_all)
        await c.run_sync(Base.metadata.create_all)
    return eng, async_sessionmaker(eng, expire_on_commit=False)


def pct(xs, q):
    s = sorted(xs)
    return round(s[min(len(s) - 1, int(len(s) * q))], 3) if s else None


async def bench_handover(rng) -> dict:
    s_on = get_settings().model_copy(update={"intel_capture_enabled": True})
    s_off = get_settings().model_copy(update={"intel_capture_enabled": False})

    class NullSession:
        async def __aenter__(self):
            raise RuntimeError("not used")

        async def __aexit__(self, *a):
            return False

    import logging

    logging.getLogger("app.intel.capture").setLevel(logging.CRITICAL)   # the null writer is meant to fail
    caps = [cycle(i, rng) for i in range(50)]
    out = {}
    for name, st in (("capture_off", s_off), ("capture_on", s_on)):
        d = CaptureDispatcher(st, lambda: NullSession())
        times = []
        for c in caps:
            t = time.perf_counter()
            if d.enabled:                  # what scanner_worker does in the cycle: collect + submit
                c2 = CycleCapture(c.cycle_id, c.observed_at, dict(c.candidates), dict(c.with_market),
                                  dict(c.rejected), list(c.scored))
                d.submit(c2)
            times.append((time.perf_counter() - t) * 1e6)
            await d.wait()
        out[name] = {"p50_us": pct(times, .5), "p95_us": pct(times, .95)}
    return out


async def bench_capture(url: str, cycles: int, rng) -> dict:
    res = {}
    for profile, every, min_score in (("default", 5, 50), ("lean", 15, 60)):
        eng, sf = await fresh(url)
        base = await size_bytes(eng)
        full_ms, lean_ms = [], []
        rows = {}
        for i in range(cycles):
            cap = cycle(i, rng)
            full = i % every == 0
            t = time.perf_counter()
            async with sf() as s:
                st = await write_capture(s, cap, research_min_score=min_score, negative_rate=0.05, full=full)
                await s.commit()
            (full_ms if full else lean_ms).append((time.perf_counter() - t) * 1000)
            for k, v in st.items():
                rows[k] = rows.get(k, 0) + (v if isinstance(v, int) else 0)
        if eng.dialect.name == "postgresql":
            async with eng.connect() as c:
                await c.execute(text("analyze"))
        grown = await size_bytes(eng) - base
        per_cycle = grown / cycles
        res[profile] = {"cycles": cycles, "every_n": every, "research_min_score": min_score,
                        "write_ms_full_p50": pct(full_ms, .5), "write_ms_full_p95": pct(full_ms, .95),
                        "write_ms_light_p50": pct(lean_ms, .5), "write_ms_light_p95": pct(lean_ms, .95),
                        "rows_written": rows, "bytes_total": grown, "bytes_per_cycle": round(per_cycle),
                        "capture_mb_per_day_at_60s_cycles": round(per_cycle * 1440 / 1e6, 1)}
        await eng.dispose()
    # bytes per price point (the outcome tracker's dominant table)
    eng, sf = await fresh(url)
    from app.intel.models import PriceObservation
    from app.intel.store import insert_ignore

    base = await size_bytes(eng)
    n = 20_000
    async with sf() as s:
        await insert_ignore(s, PriceObservation, [{
            "chain": "solana", "token_address": POOL[i % 1500], "ts": T0 + timedelta(seconds=i), "interval_s": 0,
            "price_usd": Decimal("0.000123456789"), "liquidity_usd": Decimal("45678.12"), "present": True,
            "source": "dexscreener"} for i in range(n)], ["chain", "token_address", "ts", "source"])
        await s.commit()
    res["price_point_bytes"] = round((await size_bytes(eng) - base) / n)
    await eng.dispose()
    return res


def research_factory(url: str):
    """The intel session factory the worker would use: the dedicated research pool when this code has one
    (app.intel.db), else the shared scanner pool (older code). Returns (engine or None, factory, label)."""
    try:
        from app.intel.db import research_engine
    except ImportError:
        return None, None, "shared_pool"
    eng = research_engine(get_settings(), url)
    return eng, async_sessionmaker(eng, expire_on_commit=False), "research_pool"


async def bench_contention(url: str, rng) -> dict:
    """A scanner-like cycle (8 indexed reads, 1 write, ~3 ms of CPU) on the scanner pool, idle and while the intel
    workloads run (10 capture writes + one Smart Money pass). Also the event-loop lag: how late a 10 ms timer
    fires, which separates CPU starvation of the shared event loop from database waits."""
    from app.intel.sm.engine import SmartMoneyEngine
    from app.models import Token

    import os

    # BENCH_SCANNER_DB: the scanner on another database file, so only CPU / event-loop effects remain (a local
    # proxy for PostgreSQL, where research and scanner writes do not share SQLite's single writer lock)
    sep = os.environ.get("BENCH_SCANNER_DB")
    eng, sf = await fresh(sep or url)
    ieng, isf, pool = research_factory(url)
    if sep:
        await (await fresh(url))[0].dispose()
        if isf is None:
            ieng0 = create_async_engine(url, connect_args={"timeout": 30})
            isf = async_sessionmaker(ieng0, expire_on_commit=False)
    isf = isf or sf
    await seed_wallets(isf, wallets=30, trades=30)
    async with sf() as s:
        for i in range(400):
            s.add(Token(chain=Chain.solana, address=f"Seed{i:040d}", symbol="S"))
        await s.commit()
    for i in range(10):                       # snapshots for the SM token-score step
        async with isf() as s:
            await write_capture(s, cycle(500 + i, rng), research_min_score=50, negative_rate=0.05)
            await s.commit()
    errors = {"idle": 0, "busy": 0}

    async def scanner_cycle(tag: str) -> float:
        from sqlalchemy.exc import OperationalError

        t = time.perf_counter()
        try:
            async with sf() as s:
                for k in range(8):
                    await s.execute(select(Token.id).where(Token.chain == Chain.solana,
                                                           Token.address == f"Seed{rng.randrange(400):040d}"))
                s.add(Token(chain=Chain.solana, address=f"Scan{rng.random():.12f}"[:44], symbol="S"))
                await s.commit()
        except OperationalError:              # SQLite: "database is locked" (single writer)
            errors[tag] += 1
        x = 0.0
        for k in range(30_000):               # ~3 ms of scoring-like CPU
            x += k * 0.5
        return (time.perf_counter() - t) * 1000

    lags: dict[str, list] = {"idle": [], "busy": [], "busy_capture": [], "busy_sm": []}
    phase = ["idle"]
    sub = ["capture"]
    stop = asyncio.Event()

    async def lag_monitor():
        while not stop.is_set():
            t = time.perf_counter()
            await asyncio.sleep(0.01)
            v = max(0.0, (time.perf_counter() - t) * 1000 - 10)     # Windows timers may fire early: clip at 0
            lags[phase[0]].append(v)
            if phase[0] == "busy":
                lags["busy_" + sub[0]].append(v)

    import importlib

    for mod in ("app.intel.sm.engine", "app.intel.sm.discovery", "app.intel.sm.graph", "app.intel.sm.cluster",
                "app.intel.sm.attribution", "app.intel.sm.accumulation", "app.intel.sm.insider",
                "app.intel.sm.classify", "app.intel.sm.scoring", "app.intel.sm.metrics", "app.intel.sm.copyability",
                "app.intel.sm.sync", "app.intel.sm.registry", "app.intel.sm.reconstruct"):
        try:                                   # one-time imports happen at worker start in production
            importlib.import_module(mod)
        except ImportError:
            pass
    mon = asyncio.create_task(lag_monitor())
    idle = [await scanner_cycle("idle") for _ in range(80)]
    phase[0] = "busy"
    st = get_settings().model_copy(update={"intel_sm_enabled": True})
    done = asyncio.Event()

    load_caps = [cycle(1000 + i, rng) for i in range(10)]    # generated before timing (synthetic data is CPU)

    async def intel_load():
        try:
            for cap in load_caps:
                async with isf() as s:
                    await write_capture(s, cap, research_min_score=50, negative_rate=0.05)
                    await s.commit()
            sub[0] = "sm"
            t = time.perf_counter()
            r = await SmartMoneyEngine(st, isf).run_once(T0 + timedelta(days=5))
            return (time.perf_counter() - t), r
        finally:
            done.set()

    async def busy_cycles():
        out = []
        while not done.is_set() or len(out) < 80:
            out.append(await scanner_cycle("busy"))
        return out

    (sm_s, sm_out), busy = await asyncio.gather(intel_load(), busy_cycles())
    stop.set()
    await mon
    await eng.dispose()
    if ieng is not None:
        await ieng.dispose()

    def summ(xs):
        return {"n": len(xs), "p50": pct(xs, .5), "p95": pct(xs, .95), "p99": pct(xs, .99),
                "max": round(max(xs), 3) if xs else None}
    p95i, p95b = pct(idle, .95), pct(busy, .95)
    return {"intel_pool": pool,
            "scanner_cycle_ms_idle": summ(idle), "scanner_cycle_ms_with_intel": summ(busy),
            "scanner_cycle_p95_degradation_pct": round((p95b / p95i - 1) * 100, 1) if p95i else None,
            "event_loop_lag_ms_idle": summ(lags["idle"]), "event_loop_lag_ms_with_intel": summ(lags["busy"]),
            "event_loop_lag_ms_during_capture": summ(lags["busy_capture"]),
            "event_loop_lag_ms_during_sm_pass": summ(lags["busy_sm"]),
            "scanner_errors": errors,
            "sm_engine_pass_s": round(sm_s, 3),
            "sm_engine_steps_s": sm_out.get("_timing_s"),
            "sm_engine_errors": [k for k, v in sm_out.items() if isinstance(v, dict) and "error" in v]}


async def bench_early_contention(url: str, rng, tokens: int = 200, trades: int = 30) -> dict:
    """Scanner-like cycles idle and while the early-discovery engine ingests a synthetic stream (creates, trades,
    curve updates for `tokens` tokens) and evaluates them. Same scanner cycle and lag monitor as above."""
    import base64
    import struct

    from app import discovery_tap
    from app.intel.early.engine import EarlyEngine
    from app.models import Token

    eng, sf = await fresh(url)
    ieng, isf, _pool = research_factory(url)
    isf = isf or sf
    async with sf() as s:
        for i in range(400):
            s.add(Token(chain=Chain.solana, address=f"Seed{i:040d}", symbol="S"))
        await s.commit()
    now = T0 + timedelta(minutes=10)
    tap = discovery_tap.Tap(200_000)

    def put(source, kind, at, **data):
        tap.q.append({"seq": 0, "source": source, "kind": kind, "wall": at.timestamp(), "mono": 0.0, "data": data})

    for k in range(tokens):                    # generated before timing
        mint = f"BenchMint{k:035d}"
        t0 = T0 + timedelta(seconds=k)
        put("pumpportal", "create", t0, msg={"txType": "create", "mint": mint, "traderPublicKey": f"Dev{k}",
                                              "signature": f"c{k}", "initialBuy": 1e7, "solAmount": 0.5})
        for j in range(trades):
            at = t0 + timedelta(seconds=1 + j * 3)
            side = "buy" if rng.random() < 0.7 else "sell"
            put("pumpportal", side, at, msg={"txType": side, "mint": mint, "traderPublicKey": f"W{rng.randrange(500)}",
                                             "signature": f"s{k}-{j}", "solAmount": round(rng.uniform(0.05, 2), 4),
                                             "tokenAmount": round(rng.uniform(1e5, 5e6), 2)})
            raw = b"\0" * 8 + struct.pack("<QQQQQ", 10 ** 15, 30 * 10 ** 9 + j * 10 ** 9, 7 * 10 ** 14 - j * 10 ** 12,
                                          j * 10 ** 9, 10 ** 15) + b"\0"
            put("helius_curve", "curve_account", at, mint=mint, data=base64.b64encode(raw).decode(), slot=1000 + j)
    st = get_settings().model_copy(update={"intel_early_enabled": True, "intel_early_tokens_per_pass": 300})
    errors = {"idle": 0, "busy": 0}

    async def scanner_cycle(tag: str) -> float:
        from sqlalchemy.exc import OperationalError

        t = time.perf_counter()
        try:
            async with sf() as s:
                for _ in range(8):
                    await s.execute(select(Token.id).where(Token.chain == Chain.solana,
                                                           Token.address == f"Seed{rng.randrange(400):040d}"))
                s.add(Token(chain=Chain.solana, address=f"Scan{rng.random():.12f}"[:44], symbol="S"))
                await s.commit()
        except OperationalError:
            errors[tag] += 1
        x = 0.0
        for k in range(30_000):
            x += k * 0.5
        return (time.perf_counter() - t) * 1000

    lags: dict[str, list] = {"idle": [], "busy": []}
    phase = ["idle"]
    stop = asyncio.Event()

    async def lag_monitor():
        while not stop.is_set():
            t = time.perf_counter()
            await asyncio.sleep(0.01)
            lags[phase[0]].append(max(0.0, (time.perf_counter() - t) * 1000 - 10))

    mon = asyncio.create_task(lag_monitor())
    idle = [await scanner_cycle("idle") for _ in range(80)]
    phase[0] = "busy"
    done = asyncio.Event()

    async def load():
        try:
            t = time.perf_counter()
            r = await EarlyEngine(st, isf, tap, clock=lambda: now).run_once(now)
            return time.perf_counter() - t, r
        finally:
            done.set()

    async def busy_cycles():
        out = []
        while not done.is_set() or len(out) < 80:
            out.append(await scanner_cycle("busy"))
        return out

    (secs, r), busy = await asyncio.gather(load(), busy_cycles())
    stop.set()
    await mon
    await eng.dispose()
    if ieng is not None:
        await ieng.dispose()

    def summ(xs):
        return {"n": len(xs), "p50": pct(xs, .5), "p95": pct(xs, .95), "p99": pct(xs, .99),
                "max": round(max(xs), 3) if xs else None}
    p95i, p95b = pct(idle, .95), pct(busy, .95)
    return {"stream_items": tokens * (1 + 2 * trades), "tokens": tokens,
            "scanner_cycle_ms_idle": summ(idle), "scanner_cycle_ms_with_early": summ(busy),
            "scanner_cycle_p95_degradation_pct": round((p95b / p95i - 1) * 100, 1) if p95i else None,
            "event_loop_lag_ms_idle": summ(lags["idle"]), "event_loop_lag_ms_with_early": summ(lags["busy"]),
            "scanner_errors": errors, "early_pass_s": round(secs, 3), "early_steps_s": r.get("_timing_s"),
            "early_evaluated": (r.get("evaluate") or {}).get("scores"),
            "early_errors": [k for k, v in r.items() if isinstance(v, dict) and "error" in v]}


async def bench_memory(rng) -> dict:
    """Python heap growth over 40 capture builds (steady state: should stay flat)."""
    import gc
    import tracemalloc

    from app.intel.capture import build_records

    tracemalloc.start()
    sizes = []
    for i in range(40):
        build_records(cycle(2000 + i, rng), research_min_score=50, negative_rate=0.05, shadow=False,
                      max_rows=2000, full=True, recent=set())
        gc.collect()
        sizes.append(tracemalloc.get_traced_memory()[0])
    tracemalloc.stop()
    return {"heap_kb_after_10": round(sizes[9] / 1024), "heap_kb_after_40": round(sizes[-1] / 1024)}


async def seed_wallets(sf, wallets: int, trades: int) -> None:
    from app.models import SmartWallet, WalletSource, WalletTrade

    rng = random.Random(5)
    async with sf() as s:
        for w in range(wallets):
            addr = f"BenchW{w:036d}"
            s.add(SmartWallet(chain=Chain.solana, address=addr, source=WalletSource.manual,
                              created_at=T0 - timedelta(days=30)))
            for i in range(trades):
                tok = POOL[rng.randrange(300)]
                t = T0 + timedelta(hours=rng.uniform(0, 96))
                r = rng.uniform(-0.5, 1.0)
                s.add(WalletTrade(chain=Chain.solana, wallet=addr, token_address=tok, tx_hash=f"b{w}-{i}",
                                  amount=1000.0, usd_value=100.0, price_usd=0.1, liquidity_usd=60_000.0, side="buy",
                                  kind="buy", block_time=t, detected_at=t + timedelta(seconds=2)))
                s.add(WalletTrade(chain=Chain.solana, wallet=addr, token_address=tok, tx_hash=f"s{w}-{i}",
                                  amount=1000.0, usd_value=100.0 * (1 + r), price_usd=0.1 * (1 + r),
                                  liquidity_usd=60_000.0, side="sell", kind="sell", block_time=t + timedelta(minutes=30),
                                  detected_at=t + timedelta(minutes=30, seconds=2)))
        await s.commit()


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=None)
    ap.add_argument("--cycles", type=int, default=60)
    ap.add_argument("--out", default=None)
    ap.add_argument("--only", default=None, help="contention | early: run only that benchmark")
    a = ap.parse_args()
    url = a.db or "sqlite+aiosqlite:///" + os.path.join(tempfile.mkdtemp(), "bench.db").replace("\\", "/")
    rng = random.Random(42)
    out = {"synthetic": True, "note": "synthetic workload on this machine; not a production measurement",
           "db": url.split("://")[0], "python": sys.version.split()[0]}
    if a.only is None:
        out["handover"] = await bench_handover(rng)
        out["capture"] = await bench_capture(url, a.cycles, rng)
    if a.only in (None, "contention"):
        out["contention"] = await bench_contention(url, rng)
    if a.only in (None, "early"):
        out["early_contention"] = await bench_early_contention(url, rng)
    if a.only is None:
        out["memory"] = await bench_memory(rng)
    txt = json.dumps(out, indent=1, default=str)
    print(txt)
    if a.out:
        Path(a.out).write_text(txt, encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
