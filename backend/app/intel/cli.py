"""Research jobs from the shell (outside the API and the scanner):

  python -m app.intel.cli backfill-legacy [--batches 50]
  python -m app.intel.cli backfill-candles [--per-minute 10] [--max-requests 200]
  python -m app.intel.cli outcomes-once
  python -m app.intel.cli backtest [--config cfg.json] [--split all|train|validation|test] [--final]
  python -m app.intel.cli baseline [--horizon 24h] [--legacy]
  python -m app.intel.cli coverage | health | retention | wallets

All of it is read-only towards trading: no order, no signal, no executor.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path


def _dump(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


async def _main(a: argparse.Namespace) -> None:
    from app.config import get_settings
    from app.db import SessionLocal, engine, init_db

    s = get_settings()
    await init_db()
    try:
        async with SessionLocal() as session:
            if a.cmd == "backfill-legacy":
                from app.intel.backfill import legacy_import

                _dump(await legacy_import(session, max_batches=a.batches, research_min_score=s.intel_research_min_score,
                                          negative_rate=s.intel_negative_sample_rate,
                                          v1_threshold=s.live_signal_min_score))
            elif a.cmd == "backfill-candles":
                from sqlalchemy import select

                from app.intel.backfill import gecko_candles
                from app.intel.ratelimit import RateLimited, RequestBudget
                from app.models import Chain, Token
                from app.scanner_worker import GeckoTerminalClient, GeckoUnavailable, Http

                from app.cache import Cache

                http = Http(s)
                # the server-wide GeckoTerminal budget (Redis window shared with the worker and the API), plus
                # this job's own smaller cap: the backfill never takes the scanner's quota
                gecko = GeckoTerminalClient(http, Cache(s.redis_url, settings=s))

                async def fetch(chain, pool, before):
                    try:
                        return await gecko.ohlcv(Chain(chain), pool, aggregate_minutes=15, limit=110,
                                                 before_ts=before)
                    except GeckoUnavailable as e:
                        raise RateLimited() from e

                async def pool_of(chain, addr):
                    return (await session.execute(select(Token.pair_address).where(
                        Token.chain == Chain(chain), Token.address == addr))).scalar_one_or_none()
                try:
                    _dump(await gecko_candles(session, fetch, pool_of,
                                              budget=RequestBudget(per_minute=a.per_minute, total=a.max_requests)))
                finally:
                    await http.close()
            elif a.cmd == "outcomes-once":
                from app.intel.outcomes import OutcomeTracker, dexscreener_fetch
                from app.scanner_worker import DexScreenerClient, Http

                http = Http(s)
                try:
                    _dump(await OutcomeTracker(s, SessionLocal, dexscreener_fetch(DexScreenerClient(http))).run_once())
                finally:
                    await http.close()
            elif a.cmd == "backtest":
                from app.intel.backtest import StrategyConfig
                from app.intel.runner import create_run, execute_run

                cfg = StrategyConfig.from_dict(json.loads(Path(a.config).read_text())) if a.config else StrategyConfig()
                run = await create_run(session, cfg, split=a.split, final=a.final, created_by="cli")
                await session.commit()
                run = await execute_run(session, run, s)
                _dump({"run_id": run.run_id, "status": run.status, "error": run.error, "metrics": run.metrics})
            elif a.cmd == "baseline":
                from app.intel.report import baseline_report

                _dump(await baseline_report(session, horizon=a.horizon, include_legacy=a.legacy))
            elif a.cmd == "coverage":
                from app.intel.backfill import coverage_report

                _dump(await coverage_report(session))
            elif a.cmd == "health":
                from app.intel.monitoring import health

                _dump(await health(session, s))
            elif a.cmd == "wallets":
                from app.intel.wallets import snapshot_wallets

                n = await snapshot_wallets(session)
                await session.commit()
                _dump({"wallet_snapshots": n})
            elif a.cmd == "retention":
                from app.intel.retention import apply_retention

                out = await apply_retention(session, s)
                await session.commit()
                _dump(out)
    finally:
        await engine.dispose()


def main() -> None:
    p = argparse.ArgumentParser(prog="python -m app.intel.cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backfill-legacy")
    b.add_argument("--batches", type=int, default=50)
    c = sub.add_parser("backfill-candles")
    c.add_argument("--per-minute", type=int, default=10)
    c.add_argument("--max-requests", type=int, default=200)
    sub.add_parser("outcomes-once")
    t = sub.add_parser("backtest")
    t.add_argument("--config")
    t.add_argument("--split", default="all", choices=["all", "train", "validation", "test"])
    t.add_argument("--final", action="store_true")
    r = sub.add_parser("baseline")
    r.add_argument("--horizon", default="24h")
    r.add_argument("--legacy", action="store_true")
    for name in ("coverage", "health", "retention", "wallets"):
        sub.add_parser(name)
    asyncio.run(_main(p.parse_args()))


if __name__ == "__main__":
    main()
