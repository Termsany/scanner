"""Migrations and storage: additive tables, exact decimals, integer base units, unique constraints."""

import asyncio
import os
import tempfile

_tmp = tempfile.mkdtemp()
os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{_tmp}/intel_storage.db".replace("\\", "/"))
os.environ.setdefault("REDIS_URL", "")
from decimal import Decimal

import pytest
from sqlalchemy import Column, Integer, MetaData, String, Table, inspect, select, text
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.ext.asyncio import create_async_engine

from app.intel.models import BacktestRun, BacktestTrade, PriceObservation, SignalEvent
from app.models import Base
from tests.intel_helpers import T0, run_db

INTEL = {"intel_candidate_observations", "intel_feature_snapshots", "intel_signal_events", "intel_signal_outcomes",
         "intel_price_observations", "intel_wallet_perf_snapshots", "intel_market_regime_snapshots",
         "intel_strategy_versions", "intel_backtest_runs", "intel_backtest_trades", "intel_data_quality_events",
         "intel_job_checkpoints"}


def test_migration_is_additive_on_an_existing_database():
    """An existing database (old tables with data, no intel tables) gains the intel tables; old rows untouched."""
    from app import db as db_mod

    async def go():
        tmp = tempfile.mkdtemp()
        eng = create_async_engine(f"sqlite+aiosqlite:///{tmp}/old.db".replace("\\", "/"))
        old = MetaData()
        Table("tokens_legacy_probe", old, Column("id", Integer, primary_key=True), Column("v", String(8)))
        async with eng.begin() as c:
            # the pre-V2 schema: every existing table, none of the intel ones
            await c.run_sync(lambda sc: Base.metadata.create_all(
                sc, tables=[t for n, t in Base.metadata.tables.items() if not n.startswith("intel_")]))
            await c.run_sync(old.create_all)
            await c.execute(text("INSERT INTO tokens_legacy_probe (v) VALUES ('keep')"))
        before = await _tables(eng)
        assert not (INTEL & before)
        orig = db_mod.engine
        db_mod.engine = eng
        try:
            await db_mod.init_db()
            await db_mod.init_db()          # idempotent
        finally:
            db_mod.engine = orig
        after = await _tables(eng)
        assert INTEL <= after and before <= after
        async with eng.connect() as c:
            assert (await c.execute(text("SELECT v FROM tokens_legacy_probe"))).scalar() == "keep"
            cols = await c.run_sync(lambda sc: {x["name"] for x in inspect(sc).get_columns("tokens")})
        assert "alpha_score" in cols
        await eng.dispose()
    asyncio.run(go())


async def _tables(eng):
    async with eng.connect() as c:
        return set(await c.run_sync(lambda sc: inspect(sc).get_table_names()))


def test_decimal_columns_are_exact_and_base_units_whole():
    async def body(factory):
        async with factory() as s:
            s.add(PriceObservation(chain="solana", token_address="A", ts=T0, interval_s=0,
                                   price_usd=Decimal("0.000000012345678901"), source="t"))
            run = BacktestRun(run_id="r1", strategy_id="x", strategy_version="1", feature_schema_version="f",
                              config={}, config_hash="h", seed=1)
            s.add(run)
            await s.commit()
            got = (await s.execute(select(PriceObservation.price_usd))).scalar()
            assert got == Decimal("0.000000012345678901")          # no float rounding
            s.add(BacktestTrade(run_pk=run.id, seq=1, chain="solana", token_address="A", signal_time=T0,
                                size_usd=Decimal("0.1"), exit_reason="x", status="filled"))
            await s.commit()
            assert (await s.execute(select(BacktestTrade.size_usd))).scalar() == Decimal("0.1")

        from app.intel.models import RawUnits
        t = RawUnits()
        from sqlalchemy.dialects import sqlite
        assert t.process_bind_param(Decimal(2**255), sqlite.dialect()) == str(2**255)   # uint256 fits
        with pytest.raises(ValueError):
            t.process_bind_param(Decimal("1.5"), sqlite.dialect())                     # base units are integers
        with pytest.raises(ValueError):
            t.process_bind_param(float("nan"), sqlite.dialect())
    run_db(body)


def test_unique_constraints_reject_duplicates():
    async def body(factory):
        async with factory() as s:
            kw = dict(event_key="k", strategy_id="v1_baseline", strategy_version="1", mode="research",
                      decision="rejected", state="TRACKING", chain="solana", token_address="A", signal_time=T0)
            s.add(SignalEvent(**kw))
            await s.commit()
            s.add(SignalEvent(**kw))
            with pytest.raises((IntegrityError, StatementError)):
                await s.commit()
    run_db(body)


def test_storage_estimate_inputs_are_documented():
    """The storage estimate in DATA_DICTIONARY.md must exist (numbers are explained there, not computed here)."""
    from pathlib import Path

    doc = Path(__file__).resolve().parents[2] / "docs" / "intelligence" / "DATA_DICTIONARY.md"
    text_ = doc.read_text(encoding="utf-8")
    for days in ("30 days", "90 days", "365 days"):
        assert days in text_
