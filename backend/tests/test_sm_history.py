"""One-time V1 tracker history import into Smart Money V2 (app.intel.sm.history) and its production export query."""

from __future__ import annotations

import ast
import json
import re
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

from app.intel.sm.history import import_history, move_anchors
from tests.intel_helpers import T0, run_db

ROOT = Path(__file__).resolve().parents[2]
OWN = "OwnTradingWallet111"


def line(i: int, wallet: str = "W1", *, tracked_since=None, side: str = "buy", at=None) -> str:
    at = at or T0 + timedelta(minutes=i)
    return json.dumps({"id": i, "chain": "solana", "wallet": wallet, "token_address": f"T{i % 3}", "tx_hash": f"h{wallet}{i}",
                       "amount": 100.0 + i, "usd_value": 5.0, "price_usd": 0.05, "liquidity_usd": 1000.0,
                       "side": side, "kind": side, "block_time": at.isoformat(), "detected_at": at.isoformat(),
                       "source": "auto", "tracked_since": tracked_since.isoformat() if tracked_since else None})


async def _own(sf):
    from app.models import TradingAccount

    async with sf() as s:
        s.add(TradingAccount(name="acct", pubkey=OWN, size_usd=10.0, max_open_usd=50.0, max_daily_loss_usd=20.0,
                              take_capital_at_pct=100.0, max_hold_hours=24.0))
        await s.commit()


def test_import_is_idempotent_drops_own_wallets_and_bad_lines_and_moves_the_anchor_back():
    from app.intel.models import DataQualityEvent
    from app.intel.sm.models import SmWallet, SmWalletTx

    picked = T0 - timedelta(days=10)
    now = T0 + timedelta(days=1)
    lines = [line(i, tracked_since=picked) for i in range(6)] + ["", "{not json", "[1, 2]",
                                                                 line(9, OWN, tracked_since=picked)]

    async def body(sf):
        await _own(sf)
        first = await import_history(sf, lines, now, batch=4)
        again = await import_history(sf, lines, now, batch=4)
        async with sf() as s:
            ws = (await s.execute(select(SmWallet))).scalars().all()
            txs = (await s.execute(select(SmWalletTx))).scalars().all()
            dqs = (await s.execute(select(DataQualityEvent).where(DataQualityEvent.kind == "sm_anchor_moved"))).scalars().all()
        return first, again, ws, txs, dqs

    first, again, ws, txs, dqs = run_db(body)
    assert first["lines"] == 9 and first["invalid"] == 2 and first["rows"] == 7
    assert first["movements"] == 6 and again["movements"] == 0                 # tx_key dedupe
    assert {w.address for w in ws} == {"W1"}                                    # Sirb's own wallet never imported
    assert all(t.wallet != OWN for t in txs)
    w = ws[0]
    assert w.outcome_conditioned
    got = w.first_observed_at if w.first_observed_at.tzinfo else w.first_observed_at.replace(tzinfo=picked.tzinfo)
    assert got == picked                                                        # production's pick time
    assert first["anchors_moved"] == 1 and again["anchors_moved"] == 0 and len(dqs) == 1
    assert dqs[0].detail["wallet"] == "W1" and dqs[0].detail["to"] == picked.isoformat()


def test_anchor_never_moves_forward_never_into_the_future_and_never_for_other_wallets():
    from app.intel.sm.models import SmWallet
    from app.intel.sm.registry import ensure_wallet

    now = T0

    async def body(sf):
        async with sf() as s:
            await ensure_wallet(s, "solana", "Cond", source="v1_auto", observed_at=T0 - timedelta(days=5),
                                outcome_conditioned=True)
            await ensure_wallet(s, "solana", "Free", source="holders", observed_at=T0 - timedelta(days=1),
                                outcome_conditioned=False)
            await ensure_wallet(s, "solana", "Fut", source="v1_auto", observed_at=T0 - timedelta(days=1),
                                outcome_conditioned=True)
            await s.commit()
        n = await move_anchors(sf, {("solana", "Cond"): T0 - timedelta(days=1),      # later than the anchor
                                    ("solana", "Free"): T0 - timedelta(days=9),      # not outcome-conditioned
                                    ("solana", "Fut"): T0 + timedelta(days=1)}, now)  # in the future
        async with sf() as s:
            ws = {w.address: w for w in (await s.execute(select(SmWallet))).scalars().all()}
        return n, ws

    n, ws = run_db(body)
    assert n == 0
    day = lambda w: (w.first_observed_at.replace(tzinfo=None) - T0.replace(tzinfo=None)).days  # noqa: E731
    assert day(ws["Cond"]) == -5 and day(ws["Free"]) == -1 and day(ws["Fut"]) == -1


def test_export_query_is_read_only_and_sends_only_the_hand_over_fields():
    from app.intel.remote import TRADE_FIELDS

    sql = (ROOT / "deploy/research/export_wallet_trades.sql").read_text(encoding="utf-8")
    body = "\n".join(x for x in sql.splitlines() if not x.lstrip().startswith("--")).lower()
    assert "begin transaction read only" in body
    assert not re.search(r"\b(insert|update|delete|drop|alter|truncate|create)\b", body)
    assert "trading_accounts" in body                                          # own wallets left out
    keys = set(re.findall(r"'([a-z_]+)', ", body))
    assert keys == set(TRADE_FIELDS) | {"source", "tracked_since"}
    assert "wallet_label" not in body and "pnl" not in body and "telegram" not in body


def test_history_import_cannot_reach_trading_code():
    from app.intel.sm import history

    mods = set()
    for node in ast.walk(ast.parse(Path(history.__file__).read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
        elif isinstance(node, ast.Import):
            mods.update(a.name for a in node.names)
    banned = ("app.live", "app.orders", "app.eth_trader", "app.paper", "app.curve", "app.sniper", "app.grad",
              "solders", "solana", "web3", "httpx")
    assert not [m for m in mods if any(m == b or m.startswith(b + ".") for b in banned)]
