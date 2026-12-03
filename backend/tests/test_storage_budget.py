"""Storage (Phase 9): batched retention deletes everything it should across batches and keeps what it must."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func, select

from app.intel.early.models import EdTick
from app.intel.early.normalize import Tk
from app.intel.retention import batched_delete
from app.intel.store import insert_ignore
from tests.intel_helpers import T0, run_db


def test_batched_delete_crosses_batches_and_keeps_the_rest():
    async def body(sf):
        async with sf() as s:
            rows = [Tk("solana", "B" * 43, "swap", T0 + timedelta(seconds=i), "receipt", "t", Decimal("1"),
                       tx=f"t{i}").row(None, T0) for i in range(11)]
            await insert_ignore(s, EdTick, rows, ["tick_key"])
            await s.commit()
        async with sf() as s:
            n = await batched_delete(s, EdTick, EdTick.ts < T0 + timedelta(seconds=7), batch=3)
            left = (await s.execute(select(func.count()).select_from(EdTick))).scalar()
        assert n == 7 and left == 4
    run_db(body)
