"""Create the research stack's tables in ITS OWN empty database: `python -m app.intel.research_init`.

The research stack has no API container (the API is what runs create_all in production), so this one-shot service
does it, with the research worker's secret checks (no trading secret, no backend/.env). It refuses a database that
holds user or trading rows: the research database must start empty and never be a copy of production's.
"""

from __future__ import annotations

import asyncio
import logging
import sys

log = logging.getLogger("intel.research_init")

# tables that hold production user or trading data; any row in them means this is not a research-only database
FORBIDDEN_ROWS = ("users", "trading_accounts", "live_positions", "paper_positions", "user_sessions", "withdrawals",
                  "bills")


async def init(settings) -> dict:
    from sqlalchemy import inspect, text

    import app.intel.alpha.models  # noqa: F401  (register every research table on the shared Base)
    import app.intel.early.models  # noqa: F401
    import app.intel.models  # noqa: F401
    import app.intel.sm.models  # noqa: F401
    from app.intel.db import research_engine
    from app.models import Base

    eng = research_engine(settings)
    found: dict[str, int] = {}
    try:
        async with eng.begin() as c:
            names = set(await c.run_sync(lambda sc: inspect(sc).get_table_names()))
            for t in FORBIDDEN_ROWS:
                if t in names:
                    n = int((await c.execute(text(f'SELECT count(*) FROM "{t}"'))).scalar() or 0)  # nosec B608 - fixed names
                    if n:
                        found[t] = n
            if found:
                raise SystemExit(f"research_init: refusing a database with user / trading rows: {found}")
            await c.run_sync(Base.metadata.create_all)
            tables = len(await c.run_sync(lambda sc: inspect(sc).get_table_names()))
    finally:
        await eng.dispose()
    return {"tables": tables}


def main() -> int:
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    from app.intel.worker import _isolate_settings
    from app.intel.worker_env import SecretLeak

    try:
        s = _isolate_settings()
        r = asyncio.run(init(s))
    except SecretLeak as e:
        log.error("%s", e)
        return 78
    log.info("research schema ready: %s tables", r["tables"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
