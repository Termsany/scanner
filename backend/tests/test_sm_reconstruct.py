"""Smart Money V2: trade reconstruction and exact accounting (partial exits, unknown cost, transfers, airdrops,
token-for-token swaps, failed transactions, fees, decimals, multi-hop)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from app.intel.sm.reconstruct import (USDC, WSOL, Leg, Ledger, WalletTx, classify, from_wallet_trade,
                                      movement_from_row, movement_rows, parse_solana_tx)
from tests.intel_helpers import T0

W = "Wa11et1111111111111111111111111111111111111"
TOK = "Tok1111111111111111111111111111111111111111"
TOK2 = "Tok2222222222222222222222222222222222222222"
SOL = Decimal("100")       # USD per SOL in these tests


def tx(i, legs, native=0, fee=5000, signed=True, ok=True, cp=None, dt=0, native_usd=SOL):
    return WalletTx(chain="solana", wallet=W, tx_hash=f"sig{i}", block_time=T0 + timedelta(minutes=dt),
                    detected_at=T0 + timedelta(minutes=dt, seconds=2), success=ok, signed=signed, fee_raw=fee,
                    native_raw=native, legs=legs, native_usd=native_usd, native_counterparty=cp)


def moves(*txs):
    out = []
    for t in txs:
        out += classify(t)
    return out


def test_buy_then_partial_exits_realize_exact_pnl_with_fees():
    # buy 1,000,000 tokens (6 decimals -> 1.0 token) for 1 SOL, sell half for 1 SOL, then the rest for 0.5 SOL
    led = Ledger().apply_all(moves(
        tx(1, [Leg(TOK, 1_000_000, 6)], native=-1_000_000_000, dt=0),
        tx(2, [Leg(TOK, -500_000, 6)], native=1_000_000_000, dt=5),
        tx(3, [Leg(TOK, -500_000, 6)], native=500_000_000, dt=9),
    ))
    (c,) = led.campaigns
    assert c.closed and c.known_cost and c.entries == 1 and c.exits == 2
    # lamports, exact: cost 1e9 + 5000 fee; proceeds (1e9 - 5000) + (5e8 - 5000)
    assert c.matched_cost_native == 1_000_005_000
    assert c.realized_pnl_native == (1_000_000_000 - 5000) + (500_000_000 - 5000) - 1_000_005_000
    # USD, exact Decimals: 100 + 0.0005 fee in, 100 - 0.0005 + 50 - 0.0005 out
    assert c.matched_cost_usd == Decimal("100.0005")
    assert c.realized_pnl_usd == Decimal("149.999") - Decimal("100.0005")
    assert isinstance(c.realized_pnl_usd, Decimal)
    assert abs(c.return_pct - 49.9985) < 1e-3


def test_multiple_entries_fifo_and_decimals():
    led = Ledger().apply_all(moves(
        tx(1, [Leg(TOK, 10**9, 9)], native=-10**9, fee=0, dt=0),          # 1 token at 1 SOL
        tx(2, [Leg(TOK, 10**9, 9)], native=-3 * 10**9, fee=0, dt=1),      # 1 token at 3 SOL
        tx(3, [Leg(TOK, -10**9, 9)], native=2 * 10**9, fee=0, dt=2),      # sell 1 at 2 SOL: FIFO lot 1 -> +1 SOL
    ))
    c = led.campaigns[0]
    assert not c.closed and c.realized_pnl_native == 10**9 and c.matched_cost_native == 10**9
    assert led.held(TOK) == 10**9


def test_transferred_tokens_are_never_zero_cost_profit():
    led = Ledger().apply_all(moves(
        tx(1, [Leg(TOK, 10**6, 6, counterparty="Other111")], dt=0),          # transfer in, no payment
        tx(2, [Leg(TOK, -10**6, 6)], native=5 * 10**9, dt=3),              # sold for 5 SOL
    ))
    c = led.campaigns[0]
    assert c.realized_pnl_usd == 0 and c.realized_pnl_native == 0
    assert c.unknown_cost_proceeds_usd > 0 and not c.known_cost
    assert c.return_pct is None
    assert led.summary()["unknown_cost_proceeds_usd"] > 0


def test_airdrop_unsigned_and_sale_beyond_history_are_unknown_cost():
    m = classify(tx(1, [Leg(TOK, 10**6, 6)], signed=False))
    assert [x.kind for x in m] == ["airdrop"]
    led = Ledger().apply_all(moves(tx(2, [Leg(TOK2, -10**6, 6)], native=10**9, dt=1)))   # sold without a buy
    c = led.campaigns[0]
    assert "unknown_cost_before_history" in c.flags and not c.known_cost


def test_transfer_out_removes_lots_without_realizing():
    led = Ledger().apply_all(moves(
        tx(1, [Leg(TOK, 10**6, 6)], native=-10**9, dt=0),
        tx(2, [Leg(TOK, -10**6, 6, counterparty="Cold111")], dt=1),       # moved to another wallet
    ))
    c = led.campaigns[0]
    assert c.closed and c.transferred_out_raw == 10**6 and c.realized_pnl_native == 0 and not c.known_cost


def test_wsol_and_native_are_one_asset_and_usdc_prices_trades():
    # buy with wrapped SOL (wSOL leg) -> same as native
    (m,) = classify(tx(1, [Leg(TOK, 10**6, 6), Leg(WSOL, -2 * 10**9, 9)]))
    assert m.kind == "buy" and m.quote_native == 2 * 10**9 and m.quote_usd == Decimal("200")
    # USDC-quoted sell: USD exact, no native unit
    (s,) = classify(tx(2, [Leg(TOK, -10**6, 6), Leg(USDC, 150 * 10**6, 6)]))
    assert s.kind == "sell" and s.quote_usd == Decimal("150") and s.quote_native is None


def test_token_to_token_and_multi_hop():
    ms = classify(tx(1, [Leg(TOK, -10**6, 6), Leg(TOK2, 5 * 10**6, 6)]))
    assert {(m.kind, "token_to_token" in m.flags) for m in ms} == {("sell", True), ("buy", True)}
    assert all(m.quote_usd is None and m.quote_native is None for m in ms)
    # a route through an intermediate token nets to zero and disappears
    ms = classify(tx(2, [Leg(TOK, 10**6, 6), Leg(TOK2, 0, 6)], native=-10**9))
    assert [m.kind for m in ms] == ["buy"]


def test_failed_tx_costs_only_the_fee_and_unknown_native_price():
    led = Ledger().apply_all(moves(tx(1, [Leg(TOK, 10**6, 6)], native=-10**9, ok=False, fee=80_000)))
    assert led.failed_count == 1 and led.failed_fees_native == 80_000 and not led.campaigns
    # no SOL price: the trade is still exact in lamports, USD stays unknown
    (m,) = classify(tx(2, [Leg(TOK, 10**6, 6)], native=-10**9, native_usd=None))
    assert m.kind == "buy" and m.quote_usd is None and m.quote_native == 10**9 and m.fee_usd is None


def test_parse_solana_jsonparsed_exact_units_fee_and_priority_fee():
    raw = {
        "blockTime": int(T0.timestamp()),
        "transaction": {"signatures": ["SIG"], "message": {"accountKeys": [
            {"pubkey": W, "signer": True}, {"pubkey": "Pool111", "signer": False}]}},
        "meta": {"err": None, "fee": 105_000, "preBalances": [3_000_000_000, 10], "postBalances": [1_999_895_000, 10],
                 "preTokenBalances": [], "postTokenBalances": [
                     {"mint": TOK, "owner": W, "uiTokenAmount": {"amount": "123456789", "decimals": 6}},
                     {"mint": TOK, "owner": "Pool111", "uiTokenAmount": {"amount": "1", "decimals": 6}}]},
    }
    w = parse_solana_tx(raw, W, detected_at=T0 + timedelta(seconds=3), native_usd=SOL)
    assert w.fee_raw == 105_000 and w.priority_fee_raw == 100_000
    assert w.native_raw == -1_000_000_000 and w.legs[0].raw == 123_456_789 and w.legs[0].decimals == 6
    (m,) = classify(w)
    assert m.kind == "buy" and m.quote_native == 10**9 and m.price_usd == Decimal("100") / Decimal("123.456789")


def test_rows_round_trip_and_tracker_adapter():
    ms = moves(tx(1, [Leg(TOK, 10**6, 6)], native=-10**9), tx(2, [Leg(TOK, -10**6, 6)], native=2 * 10**9, dt=4))
    rows = movement_rows(ms)
    assert len({r["tx_key"] for r in rows}) == 2

    class R:                                   # what SQLAlchemy would hand back
        def __init__(self, d):
            self.__dict__.update(d)
            self.raw_amount = Decimal(d["raw_amount"])

    back = [movement_from_row(R(r)) for r in rows]
    a, b = Ledger().apply_all(ms).campaigns[0], Ledger().apply_all(back).campaigns[0]
    assert a.realized_pnl_native == b.realized_pnl_native and a.realized_pnl_usd == b.realized_pnl_usd

    class WT:
        chain, wallet, token_address, tx_hash = "solana", W, TOK, "t1"
        amount, usd_value, side, kind = 12.5, 30.0, "buy", "buy"
        detected_at, block_time = T0, None
    m = from_wallet_trade(WT())
    assert m.kind == "buy" and m.raw == 12_500_000_000 and "tracker_float_amount" in m.flags
