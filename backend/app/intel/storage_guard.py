"""Research storage budget (single-VPS research stack, 5 GB by default; SINGLE_VPS_RESOURCE_BUDGET.md).

Measures what the research stack holds on disk: its PostgreSQL database (heap, TOAST, indexes), the WAL directory,
and the configured upper bound of its container logs (json/local driver: max-size x max-file per service, so the
bound is fixed by compose and does not need the Docker socket). The share of the budget feeds the guard rule
`research_storage_share`: SHED at 70 %, ESSENTIAL at 85 %, PAUSE at 95 %, so research slows down before the budget
is reached, and retention (allowed down to ESSENTIAL) gets the chance to free space first.
"""

from __future__ import annotations

import os
from typing import Any

# docker-compose.research.yml: logging max-size 10m x max-file 3, for each long-running service
LOG_SERVICES = ("research-postgres", "research-redis", "intel-worker", "research-guard", "research-relay")
LOG_MAX_MB_PER_SERVICE = 30.0


def log_bound_mb(services: int = len(LOG_SERVICES), per_service_mb: float = LOG_MAX_MB_PER_SERVICE) -> float:
    return services * per_service_mb


async def measure(session: Any, budget_gb: float, *, log_mb: float | None = None, top: int = 8) -> dict[str, Any]:
    """{'db_bytes', 'wal_bytes', 'log_bound_bytes', 'used_bytes', 'budget_bytes', 'share', 'tables': [...]}.
    A failed measurement leaves share None (the guard then pauses: unknown storage is not healthy)."""
    from sqlalchemy import text

    out: dict[str, Any] = {"budget_bytes": int(budget_gb * 1e9), "db_bytes": None, "wal_bytes": None,
                           "log_bound_bytes": int((log_bound_mb() if log_mb is None else log_mb) * 1e6),
                           "tables": [], "share": None}
    bind = session.bind
    dialect = bind.dialect.name if bind is not None else ""
    try:
        if dialect == "postgresql":
            out["db_bytes"] = int((await session.execute(text("SELECT pg_database_size(current_database())"))).scalar())
            try:
                out["wal_bytes"] = int((await session.execute(text(
                    "SELECT coalesce(sum(size), 0) FROM pg_ls_waldir()"))).scalar())
            except Exception:
                await session.rollback()
                out["wal_bytes"] = None          # needs pg_monitor; counted as unknown, reported
            rows = (await session.execute(text(
                "SELECT c.relname, pg_total_relation_size(c.oid), pg_indexes_size(c.oid) FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind = 'r' AND n.nspname = 'public' "
                "ORDER BY 2 DESC LIMIT :n"), {"n": top})).all()
            out["tables"] = [{"table": r[0], "total_bytes": int(r[1]), "index_bytes": int(r[2])} for r in rows]
        elif dialect == "sqlite":
            path = str(bind.url.database or "")
            out["db_bytes"] = sum(os.path.getsize(p) for p in (path, path + "-wal") if p and os.path.exists(p))
            out["wal_bytes"] = 0
    except Exception:
        try:
            await session.rollback()
        except Exception:
            pass
        return out
    if out["db_bytes"] is not None:
        used = out["db_bytes"] + (out["wal_bytes"] or 0) + out["log_bound_bytes"]
        out["used_bytes"] = used
        out["share"] = round(used / out["budget_bytes"], 4) if out["budget_bytes"] > 0 else None
    return out


def retention_cost_note() -> list[dict[str, str]]:
    """What shorter retention costs statistically (SINGLE_VPS_RESOURCE_BUDGET.md, 'Statistical cost')."""
    return [
        {"data": "raw candidate snapshots 7 d MINIMAL / 5 d BALANCED+ (was 90 d)",
         "cost": "re-scoring old candidates with new features only inside that window; signal events and their "
                 "outcomes are kept 120 d, so sample sizes for questions fixed in advance are unchanged"},
        {"data": "signal events and outcomes 120 d (was 365 d)",
         "cost": "slow-regime comparisons need ~4 months of data before older events leave; the ~700 independent "
                 "tokens per arm target is reached far earlier at the expected event rate"},
        {"data": "raw ticks 6 h then 1-min bars 7 d (BALANCED+)",
         "cost": "sub-minute microstructure studies limited to the last 6 h; bar-level features unaffected"},
        {"data": "Alpha V2 evaluations 7 d (EXTENDED only)",
         "cost": "fewer re-evaluations for ablations; the first evaluation per population event is still kept"},
    ]
