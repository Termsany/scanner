"""No later information in a historical feature; survivorship-safe loading; resumable, budgeted backfill."""

import asyncio
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.intel import features as F
from app.intel.backfill import gecko_candles, legacy_import, legacy_snapshot
from app.intel.models import (
    DataQualityEvent,
    FeatureSnapshot,
    JobCheckpoint,
    PriceObservation,
    SignalEvent,
)
from app.intel.ratelimit import RateLimited, RequestBudget, backoff_delay, with_backoff
from app.intel.runner import load_events
from app.models import Badge, Chain, MarketSnapshot, ScoreRecord, SecurityAudit, Signal, Token
from tests.intel_helpers import T0, metrics, run_db, security


def test_security_fetched_later_pushes_availability_later():
    snap = F.build_features(metrics("A"), security("A", fetched=T0 + timedelta(minutes=2)), None, None, T0)
    assert snap["available_at"] == T0 + timedelta(minutes=2)
    snap = F.build_features(metrics("A"), security("A", fetched=T0 - timedelta(minutes=2)), None, None, T0)
    assert snap["available_at"] == T0


def test_negative_token_age_is_unknown():
    snap = F.build_features(metrics("A", created=T0 + timedelta(hours=1)), None, None, None, T0)
    assert snap["features"]["token_age_minutes"] is None


def _snap_row(addr, observed, available, **kw):
    return FeatureSnapshot(snapshot_key=F.key(addr, observed.isoformat()), chain="solana", token_address=addr,
                           feature_schema_version="fs", features={"liquidity_usd": 1e6, **kw}, provenance={},
                           content_hash="h", observed_at=observed, available_at=available)


def test_backtest_loader_blocks_lookahead_and_keeps_dead_tokens():
    async def body(factory):
        async with factory() as s:
            ok = _snap_row("OK", T0, T0)
            late = _snap_row("LATE", T0, T0 + timedelta(minutes=5))
            s.add_all([ok, late])
            await s.flush()
            for addr, snap in (("OK", ok), ("LATE", late), ("DEAD", None)):
                s.add(SignalEvent(event_key=addr, strategy_id="v1_baseline", strategy_version="1",
                                  mode="production_v1", decision="signalled", state="TRACKING", chain="solana",
                                  token_address=addr, signal_time=T0, score=80.0, entry_price_usd=Decimal("1"),
                                  feature_snapshot_id=snap.id if snap else None))
            for k in range(-3, 4):      # points before, at and after the signal
                s.add(PriceObservation(chain="solana", token_address="OK", ts=T0 + timedelta(minutes=k),
                                       price_usd=Decimal("1"), source="t"))
            await s.commit()
            events, stats = await load_events(s, strategy_ids=("v1_baseline",))
            await s.commit()
            dq_n = (await s.execute(select(func.sum(DataQualityEvent.count))
                                    .where(DataQualityEvent.kind == "lookahead_blocked"))).scalar()
            return {e.token: e for e in events}, stats, dq_n
    events, stats, dq_n = run_db(body)
    assert set(events) == {"OK", "LATE", "DEAD"}                        # the dead one is not dropped
    assert events["OK"].features is not None and events["LATE"].features is None
    assert stats["lookahead_blocked"] == 1 and dq_n == 1
    assert all(p.ts > T0 for p in events["OK"].path) and len(events["OK"].path) == 3
    assert events["DEAD"].path == () and stats["no_path"] == 2


def _legacy(s, n_scores=6, audit_at=None):
    tok = Token(chain=Chain.solana, address="LEGACY111pump", symbol="LEG", dex_id="pumpswap",
                pair_address="POOL1", pair_created_at=T0 - timedelta(days=1))
    s.add(tok)
    return tok


def test_legacy_import_is_point_in_time_idempotent_and_resumable():
    async def body(factory):
        async with factory() as s:
            tok = _legacy(s)
            await s.flush()
            # the only stored audit was fetched AFTER every score: it must not be used
            s.add(SecurityAudit(token_id=tok.id, providers=["rugcheck"], is_honeypot=False, is_mintable=False,
                                fetched_at=T0 + timedelta(days=2)))
            for i in range(6):
                t = T0 + timedelta(minutes=30 * i)
                s.add(MarketSnapshot(token_id=tok.id, price_usd=1.0 + i / 10, liquidity_usd=40_000.0,
                                     volume_h1=9_000.0, market_cap=400_000.0, buys_h1=50, sells_h1=30, captured_at=t))
                s.add(ScoreRecord(token_id=tok.id, total=60 if i % 2 else 80, security=20, momentum=20,
                                  smart_money=20, badge=Badge.moderate,
                                  breakdown={"version": "1.0.0", "security": {"components": [{"key": "S1",
                                                                                              "points": 15}]}},
                                  scored_at=t + timedelta(seconds=2)))
            s.add(Signal(token_id=tok.id, score=80, badge=Badge.strong_alpha, price_usd=1.0,
                         payload={"liquidity_usd": 40_000.0}, created_at=T0 + timedelta(seconds=3)))
            await s.commit()
            a = await legacy_import(s, batch=2, max_batches=1)               # stops after one batch
            cp = await s.get(JobCheckpoint, "backfill:legacy_import")
            first_cursor = dict(cp.state)
            b = await legacy_import(s, batch=2, max_batches=50)              # resumes from the checkpoint
            c = await legacy_import(s, batch=2, max_batches=50)              # nothing new
            snaps = (await s.execute(select(FeatureSnapshot))).scalars().all()
            evs = (await s.execute(select(SignalEvent))).scalars().all()
            pts = (await s.execute(select(func.count()).select_from(PriceObservation))).scalar()
            return a, b, c, first_cursor, snaps, evs, pts
    a, b, c, cur, snaps, evs, pts = run_db(body)
    assert a["snapshots"] == 2 and cur["score_records"] == 2
    assert a["snapshots"] + b["snapshots"] == 6 and c["snapshots"] == 0 and c["events"] == 0
    assert len(snaps) == 6
    for sn in snaps:
        assert sn.features["is_honeypot"] is None                         # later audit never leaks back
        assert F.field_provenance(sn.provenance, "is_honeypot")["status"] == "not_point_in_time"
        assert sn.source == "legacy_import" and F.utc(sn.available_at) <= F.utc(sn.observed_at)
        assert sn.features["curve_status"] == "graduated"
    v1 = [e for e in evs if e.strategy_id == "v1_baseline"]
    legacy = [e for e in evs if e.strategy_id == "v1_research_legacy"]
    assert len(v1) == 1 and v1[0].legacy_signal_id is not None
    assert legacy and all(e.score < 75 for e in legacy)                # >= 75 belongs to the signals table
    assert pts == 6


def test_gecko_backfill_budget_backoff_and_resume():
    calls = []

    async def fetch(chain, pool, before):
        calls.append(pool)
        if len(calls) == 1:
            raise RateLimited(retry_after=0)
        base = int(T0.timestamp())
        return [[base + 900 * k, 1, 1.2, 0.9, 1.1, 10] for k in range(4)]

    async def pool_of(chain, addr):
        return None if addr == "NOPOOL" else "P_" + addr

    async def nosleep(_):
        return None

    async def body(factory):
        async with factory() as s:
            for i, addr in enumerate(("A1", "NOPOOL", "A2", "A3")):
                s.add(SignalEvent(event_key=addr, strategy_id="v1_baseline", strategy_version="1",
                                  mode="production_v1", decision="signalled", state="TRACKING", chain="solana",
                                  token_address=addr, signal_time=T0, entry_price_usd=Decimal("1")))
            await s.commit()
            # budget: 3 requests total -> A1 (429 + retry = 2), A2 (1) -> A3 has no budget left
            r1 = await gecko_candles(s, fetch, pool_of, budget=RequestBudget(per_minute=100, total=3),
                                     now=T0 + timedelta(days=2), sleep=nosleep)
            r2 = await gecko_candles(s, fetch, pool_of, budget=RequestBudget(per_minute=100, total=10),
                                     now=T0 + timedelta(days=2), sleep=nosleep)
            r3 = await gecko_candles(s, fetch, pool_of, budget=RequestBudget(per_minute=100, total=10),
                                     now=T0 + timedelta(days=2), sleep=nosleep)
            gaps = (await s.execute(select(func.count()).select_from(DataQualityEvent)
                                    .where(DataQualityEvent.kind == "coverage_gap"))).scalar()
            n = (await s.execute(select(func.count()).select_from(PriceObservation))).scalar()
            return r1, r2, r3, gaps, n
    r1, r2, r3, gaps, n = run_db(body)
    assert r1["rate_limited"] == 1 and r1["events"] == 2 and r1["no_pool"] == 1 and r1.get("budget_exhausted")
    assert r2["events"] == 1 and calls[-1] == "P_A3"                      # resumed at A3, not from the start
    assert r3["events"] == 0
    assert gaps == 1 and n == 3 * 4                                       # deduplicated candles, 3 tokens


def test_request_budget_and_backoff():
    clock = [0.0]
    slept = []

    async def sleep(d):
        slept.append(d)
        clock[0] += d

    async def go():
        b = RequestBudget(per_minute=2, total=5, clock=lambda: clock[0], sleep=sleep)
        for _ in range(4):
            await b.take()
        assert slept and slept[0] == pytest.approx(60.01)
        await b.take()
        from app.intel.ratelimit import BudgetExhausted
        with pytest.raises(BudgetExhausted):
            await b.take()
        n = {"i": 0}

        async def flaky():
            n["i"] += 1
            if n["i"] < 3:
                raise ConnectionError("x")
            return "ok"
        assert await with_backoff(flaky, sleep=sleep) == "ok"
    asyncio.run(go())
    import random
    assert all(0 <= backoff_delay(a, rng=random.Random(1)) <= min(60, 2 ** a) for a in range(10))


def test_wallet_snapshots_are_point_in_time_and_idempotent():
    from app.intel.models import WalletPerformanceSnapshot
    from app.intel.wallets import snapshot_wallets
    from app.models import WalletTrade

    async def body(factory):
        async with factory() as s:
            def tr(i, side, pnl, at):
                return WalletTrade(chain=Chain.solana, wallet="W1", token_address=f"T{i}", tx_hash=f"h{i}",
                                   side=side, pnl_usd=pnl, detected_at=at)
            s.add_all([tr(1, "buy", None, T0 - timedelta(days=2)), tr(2, "sell", 50.0, T0 - timedelta(days=1)),
                       tr(3, "sell", -20.0, T0 - timedelta(hours=1)), tr(4, "sell", 999.0, T0 + timedelta(hours=1))])
            await s.commit()
            a = await snapshot_wallets(s, at=T0)
            b = await snapshot_wallets(s, at=T0)
            await s.commit()
            return a, b, (await s.execute(select(WalletPerformanceSnapshot)
                                          .where(WalletPerformanceSnapshot.window_days == 7))).scalar_one()
    a, b, row = run_db(body)
    assert a == 2 and b == 0
    assert row.trades == 3 and row.closed_trades == 2 and row.wins == 1         # the later +999 is not known yet
    assert row.realized_pnl_usd == Decimal("30.0")
