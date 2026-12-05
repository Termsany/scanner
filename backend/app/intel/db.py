"""The research database pool.

Intel background work (capture writes, outcome tracking, Smart Money, early discovery) uses its own engine with a
small fixed pool instead of the scanner's `app.db.engine`, so research can never take a connection the scanner or
the API needs. On PostgreSQL every research connection carries server-side limits:

* statement_timeout     a research query that runs too long is cancelled (the step fails, the scanner does not)
* lock_timeout          research never queues behind a lock for long
* idle_in_transaction_session_timeout   a forgotten research transaction cannot pin rows or WAL
* application_name      `sirb-intel`, so pg_stat_activity shows research separately

SQLite has one writer for the whole file, so the same pool settings only bound the number of connections; short
research transactions (INTEL_BATCH_ROWS per transaction) are what keep the scanner's writes from waiting there.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

_ENGINES: dict[str, AsyncEngine] = {}


def research_engine(settings: Any, url: str | None = None) -> AsyncEngine:
    url = url or settings.database_url
    if url.startswith("postgresql"):
        return create_async_engine(
            url, pool_pre_ping=True, pool_size=max(1, int(settings.intel_db_pool_size)), max_overflow=0,
            pool_timeout=float(settings.intel_db_pool_timeout_s), pool_recycle=1800,
            connect_args={"server_settings": {
                "application_name": "sirb-intel",
                "statement_timeout": str(int(settings.intel_db_statement_timeout_ms)),
                "lock_timeout": str(int(settings.intel_db_lock_timeout_ms)),
                "idle_in_transaction_session_timeout": str(int(settings.intel_db_idle_tx_timeout_ms)),
            }})
    eng = create_async_engine(url, connect_args={"timeout": 30})
    if url.startswith("sqlite"):

        @event.listens_for(eng.sync_engine, "connect")
        def _pragmas(dbapi_conn, _record) -> None:  # pragma: no cover - driver hook
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.close()
    return eng


def research_sessionmaker(settings: Any) -> async_sessionmaker[AsyncSession]:
    """Process-wide research session factory for the worker (one engine per database URL)."""
    url = settings.database_url
    if url not in _ENGINES:
        _ENGINES[url] = research_engine(settings, url)
    return async_sessionmaker(_ENGINES[url], expire_on_commit=False, class_=AsyncSession)
