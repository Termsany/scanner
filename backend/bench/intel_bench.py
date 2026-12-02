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


async def bench_contention(url: str, rng) -> dict:
    """Scanner-like small reads/writes on a non-intel table while capture writes and an SM pass run."""
    from app.intel.sm.engine import SmartMoneyEngine
    from app.models import Token

    eng, sf = await fresh(url)
    await seed_wallets(sf, wallets=30, trades=30)

    errors = {"idle": 0, "busy": 0}

    async def scanner_ops(n: int, lat: list, tag: str):
        from sqlalchemy.exc import OperationalError

        for i in range(n):
            t = time.perf_counter()
            try:
                async with sf() as s:
                    s.add(Token(chain=Chain.solana, address=f"Scan{rng.random():.12f}{i}"[:44], symbol="S"))
                    await s.flush()
                    await s.execute(select(func.count()).select_from(Token))
                    await s.commit()
            except OperationalError:           # SQLite: "database is locked" (single writer)
                errors[tag] += 1
            lat.append((time.perf_counter() - t) * 1000)
            await asyncio.sleep(0.005)

    idle: list = []
    await scanner_ops(150, idle, "idle")
    busy: list = []
    st = get_settings().model_copy(update={"intel_sm_enabled": True})

    async def intel_load():
        for i in range(10):
            async with sf() as s:
                await write_capture(s, cycle(1000 + i, rng), research_min_score=50, negative_rate=0.05)
                await s.commit()
        t = time.perf_counter()
        r = await SmartMoneyEngine(st, sf).run_once(T0 + timedelta(days=5))
        return (time.perf_counter() - t), r

    (sm_s, sm_out), _ = await asyncio.gather(intel_load(), scanner_ops(150, busy, "busy"))
    await eng.dispose()
    return {"scanner_op_ms_idle": {"p50": pct(idle, .5), "p95": pct(idle, .95)},
            "scanner_op_ms_with_intel": {"p50": pct(busy, .5), "p95": pct(busy, .95)},
            "scanner_op_errors": errors,
            "sm_engine_pass_s": round(sm_s, 3),
            "sm_engine_steps_s": sm_out.get("_timing_s"),
            "sm_engine_errors": [k for k, v in sm_out.items() if isinstance(v, dict) and "error" in v]}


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
    a = ap.parse_args()
    url = a.db or "sqlite+aiosqlite:///" + os.path.join(tempfile.mkdtemp(), "bench.db").replace("\\", "/")
    rng = random.Random(42)
    out = {"synthetic": True, "note": "synthetic workload on this machine; not a production measurement",
           "db": url.split("://")[0], "python": sys.version.split()[0]}
    out["handover"] = await bench_handover(rng)
    out["capture"] = await bench_capture(url, a.cycles, rng)
    out["contention"] = await bench_contention(url, rng)
    txt = json.dumps(out, indent=1, default=str)
    print(txt)
    if a.out:
        Path(a.out).write_text(txt, encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
