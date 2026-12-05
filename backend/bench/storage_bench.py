"""Storage measurement on PostgreSQL (Phase 9). Synthetic workload; measures real on-disk bytes, not JSON length.

    python -m bench.storage_bench --db postgresql+asyncpg://... [--out storage.json]

Per unit of research data it reports: heap + TOAST + index bytes (pg_total_relation_size deltas), the average
stored size of the big JSON columns (pg_column_size, i.e. after TOAST compression), and the WAL written
(pg_wal_lsn_diff). Then it projects 7 / 30 / 90 / 365 days from explicit volume assumptions and the retention
settings. The projection is arithmetic on measured unit sizes; the volumes are assumptions printed with it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import shutil
import subprocess
import sys
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text  # noqa: E402

from bench.intel_bench import cycle, fresh  # noqa: E402
from tests.intel_helpers import T0  # noqa: E402

TABLE_SETS = {
    "alpha_v2": ["intel_av2_evaluations", "intel_av2_signals", "intel_av2_transitions", "intel_av2_phase_transitions",
                 "intel_av2_regimes", "intel_signal_events", "intel_signal_outcomes"],
    "capture": ["intel_candidate_observations", "intel_feature_snapshots", "intel_price_observations"],
    "ticks": ["intel_ed_ticks"],
}


async def sizes(eng, tables) -> int:
    async with eng.connect() as c:
        tot = 0
        for t in tables:
            v = (await c.execute(text("SELECT coalesce(pg_total_relation_size(to_regclass(:t)), 0)"), {"t": t})).scalar()
            tot += int(v or 0)
        return tot


async def lsn(eng) -> str:
    async with eng.connect() as c:
        return (await c.execute(text("SELECT pg_current_wal_lsn()::text"))).scalar()


async def wal_since(eng, a: str) -> int:
    async with eng.connect() as c:
        return int((await c.execute(text("SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), CAST(CAST(:a AS text) AS pg_lsn))"),
                                    {"a": a})).scalar())


async def measure(eng, name, tables, work, units_of) -> dict:
    async with eng.begin() as c:
        await c.execute(text("CHECKPOINT"))
    s0, w0 = await sizes(eng, tables), await lsn(eng)
    await work()
    async with eng.begin() as c:
        for t in tables:
            await c.execute(text(f"ANALYZE {t}"))
    s1, wal = await sizes(eng, tables), await wal_since(eng, w0)
    n = await units_of()
    return {"units": n, "bytes_total": s1 - s0, "bytes_per_unit": round((s1 - s0) / n) if n else None,
            "wal_bytes_per_unit": round(wal / n) if n else None, "name": name}


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", default=None)
    ap.add_argument("--passes", type=int, default=24)
    ap.add_argument("--evals-per-day", type=int, default=28_800, help="100 tokens x 12 passes/h x 24 h (upper bound)")
    ap.add_argument("--full-captures-per-day", type=int, default=288, help="1440 cycles / INTEL_CAPTURE_EVERY_N_CYCLES 5")
    ap.add_argument("--ticks-per-day", type=int, default=500_000, help="assumption; the cap is 3000/min = 4.32 M/day")
    a = ap.parse_args()
    if not a.db.startswith("postgresql"):
        raise SystemExit("PostgreSQL only: TOAST, WAL and index sizes are what this measures")
    eng, sf = await fresh(a.db)
    from app.config import Settings
    from app.intel.alpha import engine as AE
    from app.intel.capture import write_capture
    from app.intel.early.models import EdTick
    from app.intel.early.normalize import Tk
    from app.intel.store import insert_ignore
    from tests.test_alpha_v2_engine import seed, settings

    out: dict = {"synthetic": True, "postgres": None}
    async with eng.connect() as c:
        out["postgres"] = (await c.execute(text("SHOW server_version"))).scalar()

    # ---- Alpha V2: consecutive passes 5 minutes apart over a 2-hour history (overlapping paths, as in production)
    await seed(sf, until=T0 + timedelta(minutes=5 * a.passes), minutes=120 + 5 * a.passes, step=1)

    async def alpha():
        e = AE.AlphaEngine(settings(intel_alpha_v2_tokens_per_pass=100), sf)
        for i in range(a.passes):
            await e.run_once(now=T0 + timedelta(minutes=5 * i, seconds=30))

    async def n_eval():
        async with eng.connect() as c:
            return int((await c.execute(text("SELECT count(*) FROM intel_av2_evaluations"))).scalar())
    out["alpha_v2"] = await measure(eng, "alpha_v2 evaluation", TABLE_SETS["alpha_v2"], alpha, n_eval)
    async with eng.connect() as c:
        cols = {}
        for col in ("inputs", "components", "features", "explanation", "gates"):
            cols[col] = round(float((await c.execute(text(
                f"SELECT avg(pg_column_size({col})) FROM intel_av2_evaluations"))).scalar() or 0))
        cols["raw_json_inputs"] = round(float((await c.execute(text(
            "SELECT avg(octet_length(inputs::text)) FROM intel_av2_evaluations"))).scalar() or 0))
        out["alpha_v2"]["stored_column_bytes"] = cols

    # ---- V1 capture: full cycles of 300 candidates
    rng = random.Random(7)

    async def capture():
        for i in range(20):
            async with sf() as s:
                await write_capture(s, cycle(5000 + i, rng))
                await s.commit()

    async def n_cap():
        return 20
    out["capture"] = await measure(eng, "full capture (300 candidates)", TABLE_SETS["capture"], capture, n_cap)

    # ---- ticks
    async def ticks():
        tok = "StorTick1111111111111111111111111111111111"
        for b in range(10):
            rows = [Tk("solana", tok, "swap", T0 + timedelta(milliseconds=200 * (b * 2000 + i)), "receipt", "pumpportal",
                       Decimal("0.0000000312345678901234"), side=1, wallet="W" * 44, tx=f"{b}-{i}" + "x" * 80,
                       token_raw=123456789012, quote_raw=987654321).row(Decimal("187.5"), T0)
                    for i in range(2000)]
            async with sf() as s:
                await insert_ignore(s, EdTick, rows, ["tick_key"])
                await s.commit()

    async def n_tick():
        return 20_000
    out["ticks"] = await measure(eng, "raw tick", TABLE_SETS["ticks"], ticks, n_tick)

    # ---- retention effectiveness on Alpha V2 (rows linked to an episode / outcome event are kept)
    from app.intel.retention import alpha_v2_retention

    async with sf() as s:
        st = Settings(_env_file=None)
        r = await alpha_v2_retention(s, st, T0 + timedelta(days=60))
        await s.commit()
    left = await n_eval()
    out["retention"] = {"alpha_v2_deleted_after_60d": r, "evaluations_left": left,
                        "kept_share": round(left / out["alpha_v2"]["units"], 4) if out["alpha_v2"]["units"] else None,
                        "note": "kept = the first evaluation of each population event + those an episode or a "
                                "transition names; synthetic sample rate 1.0 (production default 0.25)"}

    # ---- backup overhead: compressed dump vs database size (only if pg_dump is installed)
    out["backup"] = None
    if shutil.which("pg_dump"):
        from sqlalchemy.engine import make_url

        u = make_url(a.db)
        env = {"PGPASSWORD": u.password or ""}
        import os

        p = subprocess.run(["pg_dump", "-Fc", "-h", u.host or "localhost", "-p", str(u.port or 5432), "-U",
                            u.username or "", u.database or ""], capture_output=True, env={**os.environ, **env})
        async with eng.connect() as c:
            dbsize = int((await c.execute(text("SELECT pg_database_size(current_database())"))).scalar())
        if p.returncode == 0:
            out["backup"] = {"pg_dump_custom_bytes": len(p.stdout), "database_bytes": dbsize,
                             "ratio": round(len(p.stdout) / dbsize, 3)}

    # ---- projection (retention-aware steady state)
    st = Settings(_env_file=None)
    per = {
        "alpha_v2": (out["alpha_v2"]["bytes_per_unit"], a.evals_per_day, int(st.intel_alpha_v2_retention_days)),
        "capture": (out["capture"]["bytes_per_unit"], a.full_captures_per_day, int(st.intel_retention_days)),
        "ticks_raw": (out["ticks"]["bytes_per_unit"], a.ticks_per_day, max(1, int(st.intel_tick_retention_hours) // 24)),
    }
    proj = {}
    kept = out["retention"]["kept_share"] or 0.0
    long_keep = max(int(st.intel_retention_days), int(st.intel_retention_signal_days))
    for days in (7, 30, 90, 365):
        row = {}
        for k, (b, n, keep) in per.items():
            row[k] = round((b or 0) * n * min(days, keep) / 1e9, 2)
        # Alpha V2 rows retention keeps (population anchors, episode / transition rows) live up to a year
        b, n, keep = per["alpha_v2"]
        row["alpha_v2_kept_beyond_retention"] = round((b or 0) * n * kept * max(0, min(days, long_keep) - keep) / 1e9, 2)
        wal = sum((out[x]["wal_bytes_per_unit"] or 0) * n for x, (_, n, _) in
                  (("alpha_v2", per["alpha_v2"]), ("capture", per["capture"]), ("ticks", per["ticks_raw"])))
        row["wal_written_per_day_gb"] = round(wal / 1e9, 2)
        row["total_gb"] = round(sum(v for kk, v in row.items() if kk != "wal_written_per_day_gb"), 2)
        if out["backup"]:
            row["one_compressed_backup_gb"] = round(row["total_gb"] * out["backup"]["ratio"], 2)
        proj[f"{days}d"] = row
    out["projection"] = {"assumptions": {"evals_per_day": a.evals_per_day, "full_captures_per_day": a.full_captures_per_day,
                                         "ticks_per_day": a.ticks_per_day,
                                         "retention_days": {k: v[2] for k, v in per.items()}},
                         "gb": proj,
                         "alpha_v2_kept_share": kept,
                         "excluded": "Smart Money, early-discovery events, tick bars, wallet tables (not measured "
                                     "here)"}
    txt = json.dumps(out, indent=1, default=str)
    print(txt)
    if a.out:
        Path(a.out).write_text(txt, encoding="utf-8")
    await eng.dispose()


if __name__ == "__main__":
    asyncio.run(main())
