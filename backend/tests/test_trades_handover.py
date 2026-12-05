"""Tracker-trade hand-over (single-VPS Stage D'): scanner -> production bus -> relay -> research worker -> Smart Money V2.

Production side (app.intel.remote.TradeForwarder): bounded, read-only, off by default, Sirb's own wallets and wallet
labels never leave production. Research side (ResearchWorker.handle_trades): idempotent import into Smart Money V2's
own tables only, gated by the guard's smart_money workload."""
from __future__ import annotations

import ast
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

from app.models import Chain
from tests.intel_helpers import T0, run_db
from tests.test_single_vps_stack import S, count, publish_guard

OWN = "OwnTradingWallet111"


async def seed(sf, n=3, *, own=True, at=None):
    from app.models import SmartWallet, TradingAccount, WalletSource, WalletTrade

    at = at or T0
    async with sf() as s:
        if own:
            s.add(TradingAccount(name="acct", pubkey=OWN, size_usd=10.0, max_open_usd=50.0, max_daily_loss_usd=20.0,
                                  take_capital_at_pct=100.0, max_hold_hours=24.0))
        s.add(SmartWallet(chain=Chain.solana, address="W1", label="private name", source=WalletSource.manual))
        for i in range(n):
            s.add(WalletTrade(chain=Chain.solana, wallet="W1", wallet_label="private name", token_address=f"T{i}",
                              tx_hash=f"h{i}", amount=100.0 + i, usd_value=5.0, price_usd=0.05, side="buy",
                              kind="buy", pnl_usd=12.0, detected_at=at + timedelta(seconds=i)))
        if own:
            s.add(WalletTrade(chain=Chain.solana, wallet=OWN, wallet_label="mine", token_address="TX",
                              tx_hash="own1", amount=1.0, usd_value=1.0, side="buy", kind="buy", detected_at=at))
        await s.commit()


class Pub:
    def __init__(self):
        self.sent = []

    def submit(self, kind, key, build):
        self.sent.append((kind, key, build()))


def test_forwarder_removes_own_wallets_and_labels_and_is_bounded():
    from app.intel.remote import TRADE_FIELDS, TradeForwarder

    async def body(sf):
        await seed(sf, n=5)
        pub = Pub()
        f = TradeForwarder(sf, pub, S(intel_trades_handover_enabled=True, intel_bus_trades_batch=2,
                                      intel_bus_trades_backfill_hours=10 ** 6))
        n = await f.forward_once(now=0.0)
        again = await f.forward_once(now=1.0)              # cursor moved: nothing is sent twice
        return n, again, pub.sent, f.stats

    n, again, sent, stats = run_db(body)
    assert n == 5 and again == 0
    assert stats["excluded_own"] == 1
    assert all(k == "trades" for k, _, _ in sent)
    assert max(len(b["trades"]) for _, _, b in sent) <= 2            # batch bound
    trades = [t for _, _, b in sent for t in b["trades"]]
    assert {t["wallet"] for t in trades} == {"W1"}                   # own wallet never published
    for t in trades:
        assert set(t) == set(TRADE_FIELDS) | {"source"}
        assert "wallet_label" not in t and "pnl_usd" not in t        # no private naming, no PnL
    assert {t["source"] for t in trades} == {"manual"}
    assert "private name" not in repr(sent)


def test_forwarder_start_cursor_skips_history_older_than_backfill():
    from app.intel.remote import TradeForwarder

    async def body(sf):
        from datetime import datetime, timezone

        old = datetime.now(timezone.utc) - timedelta(days=3)
        await seed(sf, n=2, own=False, at=old)
        await seed_recent(sf)
        pub = Pub()
        f = TradeForwarder(sf, pub, S(intel_bus_trades_backfill_hours=6))
        await f.forward_once(now=0.0)
        return [t["tx_hash"] for _, _, b in pub.sent for t in b["trades"]]

    async def seed_recent(sf):
        from datetime import datetime, timezone

        from app.models import WalletTrade

        async with sf() as s:
            s.add(WalletTrade(chain=Chain.solana, wallet="W2", token_address="TN", tx_hash="new1", amount=1.0,
                              side="buy", kind="buy", detected_at=datetime.now(timezone.utc)))
            await s.commit()

    assert run_db(body) == ["new1"]


def test_forwarder_failure_never_reaches_the_scanner():
    import asyncio

    from app.intel.remote import TradeForwarder

    class Boom:
        def __call__(self):
            raise RuntimeError("db down")

    f = TradeForwarder(Boom(), Pub(), S(intel_bus_trades_seconds=0.01))

    async def go():
        t = asyncio.create_task(f.run_forever())
        await asyncio.sleep(0.05)
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass

    asyncio.run(go())
    assert f.stats["errors"] >= 1


def test_handover_is_off_by_default():
    from app.config import Settings
    from app.intel.remote import research_wanted

    s = Settings(_env_file=None)
    assert s.intel_trades_handover_enabled is False
    assert research_wanted(s.model_copy(update={"intel_capture_enabled": False, "intel_discovery_enabled": False,
                                                "intel_trades_handover_enabled": True}))


def test_end_to_end_publisher_relay_worker_imports_idempotently():
    from app.intel.bus import MemoryBus, Publisher
    from app.intel.relay import Relay
    from app.intel.remote import TradeForwarder
    from app.intel.sm.models import SmWallet, SmWalletTx
    from app.intel.worker import ResearchWorker
    from app.models import WalletTrade

    async def body(sf):
        await seed(sf, n=3)
        prod, research = MemoryBus(), MemoryBus()
        st = S(intel_trades_handover_enabled=True, intel_sm_enabled=True, intel_research_profile="balanced",
               intel_bus_trades_backfill_hours=10 ** 6)
        pub = Publisher(prod, st)
        f = TradeForwarder(sf, pub, st)
        relay = Relay(prod, research)
        assert "trades" in relay.streams
        w = ResearchWorker(st, research, sf, consumer="w1", jobs=[])
        await publish_guard(research, 0, ["capture", "gaps", "outcomes", "smart_money", "maintenance"])
        before = await count(sf, WalletTrade)
        for rnd in range(2):                     # second round: forwarder restarts and re-sends the backfill
            if rnd:
                f = TradeForwarder(sf, pub, st)
            await f.forward_once(now=float(rnd))
            await pub.flush()
            await relay.pass_once()
            for _ in range(4):
                await w.consume_once(block_ms=0)
        txs = await count(sf, SmWalletTx)
        async with sf() as s:
            wallets = {(x.address, x.first_source) for x in (await s.execute(select(SmWallet))).scalars().all()}
        return txs, wallets, before, await count(sf, WalletTrade)

    txs, wallets, before, after = run_db(body)
    assert txs == 3                                   # resent rows add nothing
    assert wallets == {("W1", "v1_manual")}           # own wallet never became a research subject
    assert before == after                            # research never writes the tracker's table


def test_trades_wait_while_the_guard_does_not_allow_smart_money():
    from app.intel.bus import MemoryBus, Publisher
    from app.intel.remote import TradeForwarder
    from app.intel.sm.models import SmWalletTx
    from app.intel.worker import STREAM_WORKLOAD, ResearchWorker

    assert STREAM_WORKLOAD["trades"] == "smart_money"

    async def body(sf):
        await seed(sf, n=2, own=False)
        bus = MemoryBus()
        st = S(intel_sm_enabled=True, intel_bus_trades_backfill_hours=10 ** 6)
        pub = Publisher(bus, st)
        await TradeForwarder(sf, pub, st).forward_once(now=0.0)
        await pub.flush()
        w = ResearchWorker(st, bus, sf, consumer="w1", jobs=[])
        await publish_guard(bus, 1, ["capture", "gaps", "outcomes"])          # SHED: no smart_money
        await w.consume_once(block_ms=0)
        held = await count(sf, SmWalletTx)
        skipped = w.skips.get("smart_money", 0)
        waiting = await bus.xlen("sirb:intel:trades")
        await publish_guard(bus, 0, ["capture", "gaps", "outcomes", "smart_money"])
        w._guard_at = -1e9                                                  # re-read the decision now
        await w.consume_once(block_ms=0)
        return held, skipped, waiting, await count(sf, SmWalletTx)

    held, skipped, waiting, done = run_db(body)
    assert held == 0 and skipped >= 1 and waiting >= 1    # kept in the stream while SHED
    assert done == 2                                      # consumed once allowed


def test_worker_ignores_trades_when_smart_money_is_off():
    from app.intel.bus import MemoryBus
    from app.intel.worker import ResearchWorker

    w = ResearchWorker(S(intel_sm_enabled=False), MemoryBus(), None, consumer="w1", jobs=[])
    assert w.wants("trades") is False


def test_trade_row_never_fills_in_missing_fields():
    from app.intel.worker import trade_row

    ok = trade_row({"wallet": "W", "token_address": "T", "tx_hash": "h", "detected_at": "2026-11-01T12:00:00",
                    "amount": "1.5", "side": "buy", "kind": "buy", "chain": "solana"})
    assert ok is not None and ok.detected_at.tzinfo is not None and ok.usd_value is None
    assert trade_row({"wallet": "W", "token_address": "T", "tx_hash": "h"}) is None
    assert trade_row({"wallet": "W", "token_address": "T", "tx_hash": "h", "detected_at": "x"}) is None


def test_handover_code_has_no_trading_imports():
    root = Path(__file__).resolve().parents[1] / "app"
    banned = ("app.trading", "app.live", "app.jupiter", "app.signer", "solders", "app.paper")
    for f in ("intel/remote.py", "intel/relay.py"):
        tree = ast.parse((root / f).read_text(encoding="utf-8"))
        names = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
        names += [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
        assert not [x for x in names if x.startswith(banned)], f
