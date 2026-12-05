"""Smart Money V2 shadow engine end to end (SQLite), attribution without duplicates, isolation from trading, API
authorization and privacy, provider budgets, circuit breaker and resumable wallet sync."""

from __future__ import annotations

import ast
import asyncio
import re
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import event, func, select

from app.config import get_settings
from app.intel.sm.engine import SmartMoneyEngine
from app.intel.sm.providers import CircuitBreaker, SharedBudget
from app.intel.sm.sync import WalletSync
from tests.intel_helpers import T0, run_db

APP = Path(__file__).resolve().parents[1] / "app"
WA = "LeaderA111111111111111111111111111111111111"
OWN = "OwnAcct11111111111111111111111111111111111"


def settings(**kw):
    return get_settings().model_copy(update={"intel_sm_enabled": True, "intel_sm_discovery_token_rate": 1.0,
                                             **kw})


async def seed(sf, n=12):
    from app.intel.models import FeatureSnapshot
    from app.models import Chain, SmartWallet, TradingAccount, WalletSource, WalletTrade

    async with sf() as s:
        s.add(SmartWallet(chain=Chain.solana, address=WA, source=WalletSource.manual, enabled=True,
                          created_at=T0 - timedelta(days=10)))
        s.add(TradingAccount(name="main", pubkey=OWN, size_usd=10.0, max_open_usd=100.0, max_daily_loss_usd=50.0))
        for i in range(n):
            tok = f"Tok{i:040d}"
            t = T0 + timedelta(hours=3 * i)
            r = (30.0 if i % 3 else -10.0)
            for w in (WA, OWN):
                s.add(WalletTrade(chain=Chain.solana, wallet=w, token_address=tok, tx_hash=f"b{i}{w[:3]}", amount=1000.0,
                                  usd_value=100.0, price_usd=0.1, liquidity_usd=50_000.0, side="buy", kind="buy",
                                  block_time=t, detected_at=t + timedelta(seconds=3)))
                s.add(WalletTrade(chain=Chain.solana, wallet=w, token_address=tok, tx_hash=f"s{i}{w[:3]}",
                                  amount=1000.0, usd_value=100.0 * (1 + r / 100), price_usd=0.1 * (1 + r / 100),
                                  liquidity_usd=50_000.0, side="sell", kind="sell",
                                  block_time=t + timedelta(minutes=40), detected_at=t + timedelta(minutes=40, seconds=3)))
            s.add(FeatureSnapshot(snapshot_key=f"fs{i}", chain="solana", token_address=tok,
                                  feature_schema_version="fs-1.0.0", features={"token_age_minutes": 30,
                                                                              "smart_wallet_hits": 1},
                                  provenance={}, content_hash="h", score_components={"smart_wallets": 15.0},
                                  observed_at=t + timedelta(minutes=1), available_at=t + timedelta(minutes=1)))
        await s.commit()


def test_engine_runs_end_to_end_idempotently_and_excludes_own_wallets():
    async def body(sf):
        from app.intel.models import SignalEvent
        from app.intel.sm.models import (SmRegistryEvent, SmTokenScore, SmWallet, SmWalletEntry, SmWalletMetrics,
                                         SmWalletTx)

        await seed(sf)
        eng = SmartMoneyEngine(settings(), sf)
        now = T0 + timedelta(days=3)
        r1 = await eng.run_once(now)
        r2 = await eng.run_once(now + timedelta(hours=1))
        async with sf() as s:
            counts = {m.__name__: (await s.execute(select(func.count()).select_from(m))).scalar()
                      for m in (SmWalletTx, SmWalletMetrics, SmWalletEntry, SmTokenScore, SmRegistryEvent)}
            evs = (await s.execute(select(func.count()).select_from(SignalEvent).where(
                SignalEvent.strategy_id == "sm_wallet_entry"))).scalar()
            wallets = {w.address: w for w in (await s.execute(select(SmWallet))).scalars()}
            ts = (await s.execute(select(SmTokenScore))).scalars().all()
            states = [e.to_state for e in (await s.execute(select(SmRegistryEvent).where(
                SmRegistryEvent.address == WA).order_by(SmRegistryEvent.effective_at))).scalars()]
        return r1, r2, counts, evs, wallets, ts, states
    r1, r2, counts, evs, wallets, ts, states = run_db(body)
    assert not [k for k, v in r1.items() if isinstance(v, dict) and "error" in v], r1
    assert OWN not in wallets                                      # never a research subject
    assert counts["SmWalletTx"] == 24 and counts["SmWalletEntry"] == 12 and evs == 12   # no duplicates on rerun
    assert counts["SmTokenScore"] == 12 and all(t.v1_points == 15.0 for t in ts)
    assert wallets[WA].outcome_conditioned and states[:3] == ["DISCOVERED", "OBSERVING", "CANDIDATE"]
    assert counts["SmWalletMetrics"] == 2                          # one per pass (hourly bucket)


def test_engine_writes_only_research_tables():
    async def body(sf):
        await seed(sf, n=4)
        written: set[str] = set()
        eng = SmartMoneyEngine(settings(), sf)
        async with sf() as s:
            engine = s.bind

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def spy(conn, cursor, stmt, params, ctx, many):
            st = stmt.strip().upper()
            for verb in ("INSERT INTO ", "UPDATE ", "DELETE FROM "):
                if st.startswith(verb):
                    written.add(st[len(verb):].split()[0].strip('"'))
        await eng.run_once(T0 + timedelta(days=1))
        return written
    written = run_db(body)
    assert written and all(t.lower().startswith("intel_") for t in written), written


def test_engine_is_off_by_default_and_flags_default_off():
    s = get_settings()
    assert not s.intel_sm_enabled and not s.intel_sm_sync_enabled
    assert asyncio.run(asyncio.wait_for(SmartMoneyEngine(s, None).run_forever(), 1)) is None


def _imports(p: Path) -> set[str]:
    mods: set[str] = set()
    for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            mods |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
    return mods


def test_smart_money_v2_cannot_reach_an_executor_and_v1_does_not_read_it():
    banned = ("app.live", "app.paper", "app.eth_trader", "app.sniper", "app.orders", "app.curve_live", "app.grad",
              "app.pump_tx", "app.tx_guard", "app.wallet_check", "app.accounts", "app.billing", "app.scoring_engine")
    for p in list((APP / "intel" / "sm").glob("*.py")) + [APP / "api" / "research_sm.py"]:
        assert not [m for m in _imports(p) if m.startswith(banned)], p.name
        src = p.read_text(encoding="utf-8")
        for word in ("sendTransaction", "live_rpc_url", ".publish(", "LivePosition", "PaperPosition"):
            assert word not in src, (p.name, word)
        assert not re.search(r"(?<![A-Za-z])Signal\(", src), p.name        # never creates a V1 signal row
    for rel in ("scoring_engine.py", "live.py", "paper.py", "smart_money.py", "wallet_tracker.py", "scanner_worker.py"):
        src = (APP / rel).read_text(encoding="utf-8")
        mods = _imports(APP / rel)
        if rel == "scanner_worker.py":       # only starts the shadow engine; never reads its tables
            assert src.count("app.intel.sm") == 1 and "SmTokenScore" not in src and "intel_sm_" not in src
            continue
        assert not [m for m in mods if m.startswith("app.intel")], rel
        assert "intel_sm" not in src, rel


def test_shared_budget_keeps_a_scanner_reserve_and_breaker_opens():
    from app.cache import Cache

    async def go():
        clock = [1000.0]
        b = SharedBudget(Cache(None), "rpc", per_minute=5, reserve=3, clock=lambda: clock[0])
        research = [await b.try_take("research") for _ in range(4)]
        scanner = await b.try_take("scanner")
        clock[0] += 60
        fresh = await b.try_take("research")
        return research, scanner, fresh
    research, scanner, fresh = asyncio.run(go())
    # research stops at 2 (5 - reserve 3) and refused tries do not use the window up; the scanner still gets in
    assert research == [True, True, False, False] and scanner is True and fresh is True
    t = [0.0]
    cb = CircuitBreaker(failures_to_open=2, cooldown_s=10, clock=lambda: t[0])
    cb.failure()
    assert cb.allow()
    cb.failure()
    assert not cb.allow() and cb.state == "open"
    t[0] = 11
    assert cb.state == "half_open" and cb.allow()
    cb.failure()
    assert cb.state == "open" and cb.trips == 2


def test_wallet_sync_is_budgeted_checkpointed_and_resumes():
    W = "SyncWa11et11111111111111111111111111111111"
    base = int(T0.timestamp())

    def txj(sig, i):
        return {"blockTime": base + i * 60, "transaction": {"signatures": [sig], "message": {"accountKeys": [
            {"pubkey": W, "signer": True}]}}, "meta": {"err": None, "fee": 5000, "preBalances": [10**10],
            "postBalances": [10**10 - 10**9 - 5000], "preTokenBalances": [], "postTokenBalances": [
                {"mint": f"M{i}", "owner": W, "uiTokenAmount": {"amount": "1000", "decimals": 3}}]}}

    calls: list[str] = []
    sigs = [{"signature": f"S{i}", "blockTime": base + i * 60} for i in range(5, 0, -1)]   # newest first

    async def rpc(method, params):
        calls.append(method)
        if method == "getSignaturesForAddress":
            until = params[1].get("until")
            out = []
            for x in sigs:
                if x["signature"] == until:
                    break
                out.append(x)
            return out
        i = int(params[0][1:])
        return txj(params[0], i)

    async def body(sf):
        from app.intel.sm.models import SmWalletTx

        s_ = settings(intel_sm_history_days=3650)
        async with sf() as s:
            r1 = await WalletSync(s_, rpc, None, clock=lambda: T0 + timedelta(hours=1)).sync_wallet(s, "solana", W)
            await s.commit()
        sigs.insert(0, {"signature": "S6", "blockTime": base + 6 * 60})
        async with sf() as s:
            r2 = await WalletSync(s_, rpc, None, clock=lambda: T0 + timedelta(hours=2)).sync_wallet(s, "solana", W)
            await s.commit()
            n = (await s.execute(select(func.count()).select_from(SmWalletTx))).scalar()
        async with sf() as s:
            tight = WalletSync(s_.model_copy(update={"intel_sm_sync_max_calls": 1}), rpc, None)
            with pytest.raises(RuntimeError):
                await tight._call("getTransaction", ["S1"])
                await tight._call("getTransaction", ["S1"])
        return r1, r2, n
    r1, r2, n = run_db(body)
    assert r1["signatures"] == 5 and r1["movements"] == 5
    assert r2["signatures"] == 1 and n == 6                     # resumed from the checkpoint, no re-fetch


def test_smart_money_docs_exist_and_say_experimental():
    docs = APP.parents[1] / "docs" / "intelligence"
    for name in ("SMART_MONEY_V2.md", "WALLET_SCORING.md", "WALLET_CLASSIFICATION.md", "WALLET_CLUSTERING.md",
                 "COPY_LATENCY_RESEARCH.md", "SMART_MONEY_VALIDATION.md"):
        assert (docs / name).is_file(), name
    text_ = (docs / "WALLET_SCORING.md").read_text(encoding="utf-8")
    assert "not a probability" in text_
