"""Jupiter limit (trigger) orders in the owner's wallet, on real transactions (anonymized: every address, token,
signature and time is replaced; programs, SOL / USDC and the raw amounts are the real ones).

Observed 2026-12-04 on a live account:
  #1039 Huss: a limit BUY paid with 45 USDC, routed USDC -> SOL -> pool, filled by Jupiter's keeper. The bot
          missed it (two wallets paid something in the route), so the position's cost and tokens were short.
  #1067 PATRICK: a limit SELL. The owner's tokens went into the order vault (deposit), came back (cancel), went in
          again, and the keeper filled it in two halves paying 121.29 + 125.53 USDC. The bot booked the deposit as
          a hand sale for $0 and never saw the proceeds.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.live import CopyEngine, JupiterExecutor, LivePosition, _order_payer, _tx_deltas

FX = json.loads((Path(__file__).parent / "fixtures" / "jupiter_orders" / "jupiter_orders.json").read_text())
OWNER = FX["patrick_deposit_to_vault"]["transaction"]["message"]["accountKeys"][0]["pubkey"]


def _mint(prefix: str) -> str:
    for tx in FX.values():
        for b in tx["meta"]["postTokenBalances"] + tx["meta"]["preTokenBalances"]:
            if b["mint"].startswith(prefix):
                return b["mint"]
    raise KeyError(prefix)


HUSS, PATRICK = _mint("HussMint"), _mint("PatrickMint")
VAULT = next(b["owner"] for b in FX["patrick_deposit_to_vault"]["meta"]["postTokenBalances"]
             if b["owner"] != OWNER and b["mint"] == PATRICK)
DEPOSIT, REFUND, REDEPOSIT = 4_123_641_062_833, 4_123_641_062_833, 4_123_641_062_833
FILL1, FILL2 = 2_061_820_531_416, 2_061_820_531_417


def d(name):
    return _tx_deltas(FX[name], OWNER)


def sig(name):
    return FX[name]["transaction"]["signatures"][0]


# ---- one transaction at a time -------------------------------------------------------------------------------------
def test_usdc_multihop_limit_buy_fill_is_paid_by_the_vault():
    x = d("huss_buy_fill_usdc_multihop")
    assert x["tokens"] == {HUSS: 341_309_081_198}            # exact raw units
    assert x["sol"] == 0 and x["usd"] == 0                    # the wallet itself paid nothing
    assert x["vault"] == VAULT and x["order_sol"] == 0
    assert abs(x["order_usd"] - 45.0) < 1e-9                  # 44.91 swapped + 0.09 fee: the owner's cost


def test_sol_limit_buy_fill_still_books_as_before():
    x = d("huss_buy_fill_sol")
    assert x["tokens"] == {HUSS: 438_045_674_043}
    assert x["vault"] == VAULT and abs(x["order_sol"] - 2.15) < 1e-9 and x["order_usd"] == 0


def test_old_rule_missed_the_multihop_fill():
    """Regression: the intermediate route account paid wrapped SOL too, so 'exactly one payer' found two."""
    tx = FX["huss_buy_fill_usdc_multihop"]
    keys = [k["pubkey"] for k in tx["transaction"]["message"]["accountKeys"]]
    payers = set()
    pre = {b["accountIndex"]: b for b in tx["meta"]["preTokenBalances"]}
    for b in tx["meta"]["postTokenBalances"]:
        if b["owner"] != OWNER and b["mint"] in ("So11111111111111111111111111111111111111112",
                                                 "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"):
            if int(pre.get(b["accountIndex"], {"uiTokenAmount": {"amount": 0}})["uiTokenAmount"]["amount"]) > \
                    int(b["uiTokenAmount"]["amount"]):
                payers.add(b["owner"])
    assert len(payers) == 2                                   # what made the old code book nothing
    assert _order_payer(tx["meta"], keys, OWNER)[0] == VAULT


def test_sell_order_deposit_is_a_move_into_the_vault_not_a_sale():
    x = d("patrick_deposit_to_vault")
    assert x["tokens"] == {PATRICK: -DEPOSIT}
    assert x["moved_out"] == {PATRICK: (VAULT, DEPOSIT)} and x["usd"] == 0 and x["order_sales"] == {}


def test_cancel_brings_the_tokens_back_from_the_vault():
    x = d("patrick_refund_from_vault")
    assert x["moved_in"] == {PATRICK: (VAULT, REFUND)} and x["tokens"] == {PATRICK: REFUND}


def test_sell_fills_pay_the_owner_from_the_vaults_tokens():
    a, b = d("patrick_sell_fill_1"), d("patrick_sell_fill_2")
    assert a["tokens"] == {} and b["tokens"] == {}            # the wallet's own token balance does not move
    assert a["order_sales"] == {PATRICK: (VAULT, FILL1)} and b["order_sales"] == {PATRICK: (VAULT, FILL2)}
    assert abs(a["usd"] - 121.292003) < 1e-9 and abs(b["usd"] - 125.532081) < 1e-9


def test_usdc_deposit_and_refund_are_not_token_moves():
    assert d("usdc_deposit_to_vault")["tokens"] == {} and d("usdc_deposit_to_vault")["usd"] == -45.0
    assert d("usdc_refund_from_vault")["usd"] == 45.0


# ---- a wallet history ----------------------------------------------------------------------------------------------
class Hist(JupiterExecutor):
    def __init__(self, names, vaults=()):
        self.pubkey, self.order_vaults, self.in_orders = OWNER, set(vaults), {}
        self._names = names

    async def _wallet_history(self, mints, since):
        return [(sig(n), _tx_deltas(FX[n], OWNER)) for n in self._names]


def _sales(names, vaults=()):
    x = Hist(names, vaults)
    out = asyncio.run(x.wallet_sales({PATRICK}, datetime(2000, 1, 1, tzinfo=timezone.utc)))
    return out[PATRICK], x


def test_patrick_full_sequence_books_only_the_two_fills_with_their_usdc():
    sales, x = _sales(["patrick_deposit_to_vault", "patrick_refund_from_vault", "patrick_redeposit",
                       "patrick_sell_fill_1", "patrick_sell_fill_2"])
    assert [s["tokens_raw"] for s in sales] == [FILL1, FILL2]
    assert sum(s["tokens_raw"] for s in sales) == DEPOSIT     # exact: every raw unit accounted for
    assert abs(sum(s["usd"] for s in sales) - 246.824084) < 1e-9
    assert x.in_orders == {} and VAULT in x.order_vaults     # learned from the fills


def test_partial_fill_leaves_the_rest_in_the_order():
    sales, x = _sales(["patrick_deposit_to_vault", "patrick_sell_fill_1"])
    assert [s["tokens_raw"] for s in sales] == [FILL1]
    assert x.in_orders == {PATRICK: DEPOSIT - FILL1}


def test_open_order_with_a_known_vault_is_not_a_sale():
    sales, x = _sales(["patrick_deposit_to_vault"], vaults=[VAULT])
    assert sales == [] and x.in_orders == {PATRICK: DEPOSIT}


def test_cancelled_order_is_neither_sold_nor_parked():
    sales, x = _sales(["patrick_deposit_to_vault", "patrick_refund_from_vault"], vaults=[VAULT])
    assert sales == [] and x.in_orders == {}


def test_transfer_to_an_unknown_wallet_is_still_booked_as_before():
    """Without any sign that the receiver is an order vault, a transfer out stays a hand sale for what came back
    (nothing): the old behaviour, unchanged. The vault is learned from its first fill and kept by the engine."""
    sales, x = _sales(["patrick_deposit_to_vault"])
    assert [(s["tokens_raw"], s["usd"]) for s in sales] == [(DEPOSIT, 0.0)]


def test_huss_usdc_fill_is_a_hand_buy_with_its_cost():
    x = Hist(["huss_buy_fill_usdc_multihop"])
    buys = asyncio.run(x.wallet_buys({HUSS}, datetime(2000, 1, 1, tzinfo=timezone.utc)))[HUSS]
    assert [(b["tokens_raw"], b["sol"], round(b["usd"], 6)) for b in buys] == [(341_309_081_198, 0.0, 45.0)]


# ---- the engine: a sell order placed by hand, filled in two halves --------------------------------------------------
def test_engine_books_the_order_fills_not_the_deposit_and_never_twice():
    from tests.test_live import WalletExec, _run_wallet, _trade

    x = WalletExec()
    x.order_vaults, x.in_orders = {VAULT}, {}

    def deposit():
        x.balances["M1"] -= 1_000_000
        x.in_orders = {"M1": 1_000_000}

    def fill(n, usd, s):
        x.in_orders = {"M1": x.in_orders["M1"] - n} if x.in_orders["M1"] > n else {}
        x.sales.setdefault("M1", []).append({"sig": s, "at": datetime.now(timezone.utc), "tokens_raw": n,
                                             "sol": 0.0, "usd": usd, "order": True})

    pos, x, notes = _run_wallet([
        [_trade()],                          # the bot buys 1_000_000 for $30
        deposit, [], [],                     # the owner places a sell order: two checks, nothing booked
        lambda: fill(500_000, 25.0, "f1"), [], [],    # half fills for $25
        lambda: fill(500_000, 26.0, "f2"), [], [],    # the rest for $26
    ], x)
    p = pos[0]
    assert p.status == "closed" and p.exit_reason == "sold_by_hand" and p.tokens_raw == "0"
    assert abs(p.proceeds_usd - 51.0) < 1e-6 and abs(p.pnl_usd - 21.0) < 1e-6
    hand = [f for f in p.fills if f.get("side") == "sell_hand"]
    assert [f["sigs"] for f in hand] == [["f1"], ["f2"]]     # each fill once


# ---- the read-only reconciliation report ---------------------------------------------------------------------------
from types import SimpleNamespace  # noqa: E402

from app.jupiter_reconcile import compare, ledger  # noqa: E402


def _pos(**kw):
    base = dict(id=1, symbol="X", token_address=PATRICK, status="closed", fills=[], buy_signature=None,
                tokens_raw=0, tokens_bought_raw=0, cost_usd=0.0, proceeds_usd=0.0, pnl_usd=None, exit_reason=None)
    base.update(kw)
    return SimpleNamespace(**base)


PATRICK_SEQ = ["patrick_deposit_to_vault", "patrick_refund_from_vault", "patrick_redeposit",
               "patrick_sell_fill_1", "patrick_sell_fill_2"]


def test_ledger_sorts_the_patrick_sequence():
    e = ledger([(sig(n), d(n)) for n in PATRICK_SEQ], PATRICK, set())
    assert [x.kind for x in e] == ["deposit", "cancel", "deposit", "fill_sell", "fill_sell"]
    assert [x.tokens_raw for x in e] == [-DEPOSIT, REFUND, -REDEPOSIT, FILL1, FILL2]
    assert abs(sum(x.usd for x in e) - 246.824084) < 1e-6
    assert all(x.peer == VAULT for x in e)


def test_report_for_patrick_proposes_removing_the_0_sale_and_adding_both_fills():
    booked_sale = {"side": "sell_hand", "sig": sig("patrick_redeposit"), "usd": 0.0, "tokens_raw": REDEPOSIT}
    p = _pos(fills=[{"side": "buy", "sig": "BUY1"}, booked_sale], buy_signature="BUY1",
             cost_usd=200.0, proceeds_usd=0.0, pnl_usd=-200.0, exit_reason="sold_by_hand")
    r = compare(p, ledger([(sig(n), d(n)) for n in PATRICK_SEQ], PATRICK, set()), None, 150.0)
    ops = [x["op"] for x in r.proposed]
    assert ops == ["remove_sale", "add_sell_fill", "add_sell_fill", "result"]
    assert sum(x["tokens_raw"] for x in r.proposed if x["op"] == "add_sell_fill") == REDEPOSIT
    res = r.proposed[-1]
    assert res["proceeds_usd"] == 246.82 and res["pnl_usd"] == 46.82
    assert r.chain["in_open_order_raw"] == 0 and r.chain["sold_raw"] == REDEPOSIT


def test_report_for_huss_proposes_the_missed_usdc_fill():
    h = [(sig("huss_buy_fill_usdc_multihop"), d("huss_buy_fill_usdc_multihop"))]
    p = _pos(token_address=HUSS, status="open", tokens_raw=929_126_052_165, tokens_bought_raw=929_126_052_165,
             cost_usd=100.0, buy_signature="BUY0")
    r = compare(p, ledger(h, HUSS, set()), 929_126_052_165 + 341_309_081_198, 150.0)
    assert [x["op"] for x in r.proposed] == ["add_buy_fill", "result"]
    add = r.proposed[0]
    assert add["tokens_raw"] == 341_309_081_198 and abs(add["usd"] - 45.0) < 1e-6
    assert r.proposed[-1]["tokens_raw"] == 1_270_435_133_363 and r.proposed[-1]["cost_usd"] == 145.0
    assert len(r.differences) == 1                     # the wallet balance matches after the correction


def test_report_with_nothing_missing_proposes_nothing():
    h = [(sig("huss_buy_fill_usdc_multihop"), d("huss_buy_fill_usdc_multihop"))]
    p = _pos(token_address=HUSS, status="open", tokens_raw=341_309_081_198, buy_signature=sig("huss_buy_fill_usdc_multihop"))
    r = compare(p, ledger(h, HUSS, set()), 341_309_081_198, 150.0)
    assert r.proposed == [] and r.differences == []


def test_report_module_never_writes():
    src = (Path(__file__).parents[1] / "app" / "jupiter_reconcile.py").read_text()
    for w in ("session.add", "session.commit", ".flush(", "update(", "insert(", "delete(", "_set(", ".buy(", ".sell("):
        assert w not in src, w
    assert "SET TRANSACTION READ ONLY" in src and "live=False" in src


# ---- review hardening: a fill only counts from a vault the owner deposited the token into --------------------------
def test_fill_from_a_wallet_the_owner_never_deposited_into_is_not_a_sale():
    """Anyone can send the owner dust in a transaction that lists a Jupiter program and moves their own tokens of
    the mint. Without the owner's own deposit into that wallet it is not booked and the wallet is not learned."""
    sales, x = _sales(["patrick_sell_fill_1"])
    assert sales == [] and VAULT not in x.order_vaults


def test_a_remembered_vault_does_not_vouch_for_a_fill_without_a_deposit():
    sales, x = _sales(["patrick_sell_fill_1"], vaults=[VAULT])
    assert sales == []


def test_reconcile_report_flags_an_unverified_fill_and_does_not_count_it():
    from app.jupiter_reconcile import ledger

    hist = [(sig(n), _tx_deltas(FX[n], OWNER)) for n in ["patrick_sell_fill_1"]]
    entries = ledger(hist, PATRICK, set())
    assert [e.kind for e in entries] == ["unverified_fill"]
    full = [(sig(n), _tx_deltas(FX[n], OWNER)) for n in PATRICK_SEQ]
    assert "unverified_fill" not in [e.kind for e in ledger(full, PATRICK, set())]
