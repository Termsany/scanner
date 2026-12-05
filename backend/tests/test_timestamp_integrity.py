"""Tick timestamp integrity (Phase 9): distinct event / receipt / ingestion / availability times, unknown stays
unknown, backfill never looks available early, clock skew and delays are flagged, and the Alpha V2 loader uses
only ticks research actually had at as_of (no point-in-time leakage)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from app.intel.alpha.load import load_contexts
from app.intel.early.models import EdTick
from app.intel.early.normalize import Tk
from app.intel.store import insert_ignore
from tests.intel_helpers import T0, run_db

MINT = "TsMint1111111111111111111111111111111111111"


def tk(ts, **kw):
    return Tk("solana", MINT, "swap", ts, kw.pop("time_source", "receipt"), "pumpportal", Decimal("0.00000003"),
              side=1, wallet="W1", tx=kw.pop("tx", f"sig-{ts.isoformat()}"), **kw)


def test_receipt_tick_keeps_each_time_apart_and_unknown_stays_unknown():
    r = tk(T0).row(Decimal("150"), T0 + timedelta(seconds=2))
    assert r["received_at"] == T0 and r["ingested_at"] == T0 + timedelta(seconds=2)
    assert r["available_at"] == T0 + timedelta(seconds=2)          # research had it only after ingestion
    assert r["chain_time"] is None and r["provider_time"] is None  # pumpportal gives neither: never filled in
    assert "backfill" not in (r["flags"] or []) and "clock_skew" not in (r["flags"] or [])


def test_backfilled_tick_is_available_only_from_its_ingestion():
    old = T0 - timedelta(hours=5)
    r = tk(old, backfill=True, time_source="chain", chain_time=old).row(None, T0)
    assert r["ts"] == old and r["chain_time"] == old
    assert r["received_at"] is None and r["available_at"] == T0
    assert "backfill" in r["flags"]


def test_clock_skew_and_delayed_delivery_are_flagged_and_availability_takes_the_later_time():
    ahead = tk(T0 + timedelta(seconds=20)).row(None, T0)            # scanner clock 20 s ahead of the worker
    assert "clock_skew" in ahead["flags"] and ahead["available_at"] == T0 + timedelta(seconds=20)
    late = tk(T0).row(None, T0 + timedelta(minutes=3))               # replayed after a reconnect
    assert "delayed" in late["flags"] and late["available_at"] == T0 + timedelta(minutes=3)


def test_alpha_loader_uses_only_ticks_available_at_as_of_and_counts_legacy_ones():
    async def body(sf):
        async with sf() as s:
            rows = [tk(T0 - timedelta(minutes=5), tx="a").row(Decimal("150"), T0 - timedelta(minutes=5)),
                    # happened before as_of but reached research after it (delayed / backfilled): must not leak
                    tk(T0 - timedelta(minutes=2), tx="b", backfill=True).row(Decimal("150"), T0 + timedelta(minutes=1))]
            legacy = tk(T0 - timedelta(minutes=3), tx="c").row(Decimal("150"), None)
            legacy.update(received_at=None, ingested_at=None, available_at=None)   # written before Phase 9
            await insert_ignore(s, EdTick, rows + [legacy], ["tick_key"])
            await s.commit()
        async with sf() as s:
            ctx = (await load_contexts(s, "solana", [MINT], T0))[0][MINT]
        ticks = [t for t, _, src in ctx.price_path if src == "tick"]
        assert ticks == [T0 - timedelta(minutes=5)]
        assert ctx.ticks_unknown_availability == 1
        assert ctx.last_tick_at == T0 - timedelta(minutes=5)

    run_db(body)
