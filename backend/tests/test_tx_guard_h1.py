"""Audit follow-up H1: the minimum output of a built swap is bound to what we evaluated, and pump.fun / PumpSwap
trades only use the coin's own market. Before this fix a route with quoted output 1, a sell with minimum output
1 lamport, or a trade in a pool someone else created for the coin passed the transaction check."""

import asyncio
import struct

import pytest
from solders.instruction import AccountMeta, Instruction
from solders.pubkey import Pubkey

from app.tx_guard import TxExpect, TxRejected, canonical_pool, validate
from tests.test_tx_guard import LIMITS, OWNER, _swap_index, expect_of, fx, lookup, msg_of, rebuild

JUP_LABELS = ("jup_buy_Gma2G6", "jup_sell_Gma2G6", "jup_buy_usdt", "jup_sell_usdt")
PS_LABELS = ("pp_sell_Gma2G6", "pp_sell_A9HwEv", "pp_sell_Ba1sut", "pp_sell_FUdPXL", "pp_sell_ASieCK")


def jup_expect(f):
    e = expect_of(f)
    e.min_out = int(f["quote"]["otherAmountThreshold"])         # what app.live._send sets from the quote
    return e


def patch_jup(offset_from_end, value):
    def change(ixs):
        i = _swap_index(ixs, "JUP6")
        d = bytearray(bytes(ixs[i].data))
        d[len(d) - offset_from_end:len(d) - offset_from_end + len(value)] = value
        return ixs[:i] + [Instruction(ixs[i].program_id, bytes(d), list(ixs[i].accounts))] + ixs[i + 1:]
    return change


def sell_min(f) -> int:
    ix = next(ix for ix in msg_of(f).instructions if bytes(ix.data)[:8] == bytes([51, 230, 133, 164, 1, 127, 131, 173]))
    return struct.unpack_from("<Q", bytes(ix.data), 16)[0]


@pytest.mark.parametrize("label", JUP_LABELS)
def test_recorded_jupiter_routes_keep_the_quotes_minimum(label):
    f = fx(label)
    validate(msg_of(f), OWNER, jup_expect(f), LIMITS, lookup)


@pytest.mark.parametrize("label", ("jup_buy_Gma2G6", "jup_sell_Gma2G6"))
def test_jupiter_route_with_a_tiny_quoted_output_is_refused(label):
    m, _ = rebuild(label, patch_jup(11, struct.pack("<Q", 1)))
    with pytest.raises(TxRejected, match="minimum output"):
        validate(m, OWNER, jup_expect(fx(label)), LIMITS, lookup)


def test_jupiter_route_widening_its_own_slippage_is_refused():
    label = "jup_sell_Gma2G6"
    m, _ = rebuild(label, patch_jup(3, struct.pack("<H", 4_000)))          # 40 %, within the 50 % hard cap
    with pytest.raises(TxRejected, match="minimum output"):
        validate(m, OWNER, jup_expect(fx(label)), LIMITS, lookup)


@pytest.mark.parametrize("label", PS_LABELS)
def test_pumpportal_sell_minimum_is_checked_against_the_expected_floor(label):
    f = fx(label)
    honest = sell_min(f)
    e = expect_of(f)
    e.min_out = int(honest * 0.9)
    validate(msg_of(f), OWNER, e, LIMITS, lookup)                  # the real transaction passes

    def lower(ixs):
        i = _swap_index(ixs, "pAMM")
        d = bytearray(bytes(ixs[i].data))
        d[16:24] = struct.pack("<Q", int(honest * 0.8))
        return ixs[:i] + [Instruction(ixs[i].program_id, bytes(d), list(ixs[i].accounts))] + ixs[i + 1:]
    m, _ = rebuild(label, lower)
    with pytest.raises(TxRejected, match="minimum output"):
        validate(m, OWNER, e, LIMITS, lookup)


@pytest.mark.parametrize("label", ("pp_buy_Gma2G6", "pp_sell_Gma2G6"))
def test_pumpswap_trade_in_another_pool_for_the_coin_is_refused(label):
    def other_pool(ixs):
        i = _swap_index(ixs, "pAMM")
        a = list(ixs[i].accounts)
        a[0] = AccountMeta(Pubkey.new_unique(), False, True)
        return ixs[:i] + [Instruction(ixs[i].program_id, ixs[i].data, a)] + ixs[i + 1:]
    m, e = rebuild(label, other_pool)
    with pytest.raises(TxRejected, match="canonical pool"):
        validate(m, OWNER, e, LIMITS, lookup)


def test_canonical_pool_matches_every_recorded_pumpswap_trade():
    from app.tx_guard import PUMPSWAP_PROGRAM, decode
    from tests.test_tx_guard import DATA

    n = 0
    for f in DATA["fixtures"]:
        for ix in decode(msg_of(f), OWNER, lookup):
            if ix.program == PUMPSWAP_PROGRAM:
                assert ix.accounts[0] == canonical_pool(ix.accounts[3]), f["label"]
                n += 1
    assert n >= 10


def test_our_own_pump_trade_on_another_bonding_curve_is_refused():
    from solders.hash import Hash
    from solders.keypair import Keypair
    from solders.message import MessageV0
    from solders.transaction import VersionedTransaction

    from app import pump_tx
    from app.pump_tx import Curve
    from app.tx_guard import TOKEN_PROGRAM

    kp = Keypair()
    me, mint = str(kp.pubkey()), "ByCUjGx4FkhK7ac8Vdqzb41yScUtvG78GBYSXKsMpump"
    curve = Curve(1_000_000_000_000_000, 30_000_000_000, 800_000_000_000_000, 1_000_000_000, False,
                  str(Keypair().pubkey()), False, None)
    raw, _, _ = pump_tx.build_sell(kp, mint, curve, TOKEN_PROGRAM, 10**9, 1500, 0.0005, str(Hash.default()))
    m = VersionedTransaction.from_bytes(raw).message
    keys = list(m.account_keys)
    ixs = [Instruction(keys[ci.program_id_index], bytes(ci.data),
                       [AccountMeta(keys[i], keys[i] == kp.pubkey(), True) for i in bytes(ci.accounts)])
           for ci in m.instructions]
    i = next(i for i, ix in enumerate(ixs) if str(ix.program_id) == pump_tx.PUMP_PROGRAM)
    a = list(ixs[i].accounts)
    a[10] = AccountMeta(Pubkey.new_unique(), False, True)
    ixs[i] = Instruction(ixs[i].program_id, ixs[i].data, a)
    bad = MessageV0.try_compile(kp.pubkey(), ixs, [], Hash.default())
    with pytest.raises(TxRejected, match="bonding curve"):
        validate(bad, me, TxExpect("sell", mint, 10**9, "local"), LIMITS, lookup)


# ---- app.live wiring ---------------------------------------------------------------------------------------------
def test_provider_sell_without_an_expected_minimum_is_never_broadcast():
    from tests.solana_fakes import pumpswap_tx
    from tests.test_security_phase2 import MINT, _jup_exec

    from app.live import SwapError

    sends = []
    x, kp, mock = _jup_exec(lambda k: "", sends)

    async def go():
        try:
            await x._send_tx(pumpswap_tx(kp.pubkey(), MINT, "sell", 10, 1), expect=x._expect("sell", MINT, 10, "pumpportal"))
        finally:
            await x.close()

    with mock:
        with pytest.raises(SwapError, match="minimum output"):
            asyncio.run(go())
    assert "sendTransaction" not in sends


def test_jupiter_swap_takes_the_quotes_minimum_and_refuses_a_lower_route():
    from tests.solana_fakes import jupiter_tx
    from tests.test_security_phase2 import MINT, SOL, _jup_exec

    from app.live import SwapError

    sends = []
    x, kp, mock = _jup_exec(lambda k: jupiter_tx(k.pubkey(), SOL, MINT, 100), sends)

    async def fine(raw, mint):
        return 10**9, int(1e9) - 100 - 10_000, None

    x._simulate_buy = fine

    async def go():
        try:
            # the quote promised at least 10**12 tokens; the built route's minimum is far lower
            exp = x._expect("buy", MINT, 1_000, "jupiter")
            await x._send({"inAmount": "100", "otherAmountThreshold": str(10**12)}, exp, sim=(0, 1.0))
        finally:
            await x.close()

    with mock:
        with pytest.raises(SwapError, match="minimum output"):
            asyncio.run(go())
    assert "sendTransaction" not in sends


def test_simulated_sell_below_the_minimum_is_not_sent():
    from tests.solana_fakes import jupiter_tx
    from tests.test_security_phase2 import MINT, SOL, _jup_exec

    from app.live import SwapError

    sends = []
    x, kp, mock = _jup_exec(lambda k: jupiter_tx(k.pubkey(), MINT, SOL, 100), sends)

    async def tiny(raw, mint):
        return 0, int(1.0 * 1e9) + 1_000, None          # sold everything, got 1,000 lamports

    x._simulate_buy = tiny

    async def go():
        try:
            exp = x._expect("sell", MINT, 100, "jupiter", in_amount=100)
            exp.min_out = 10**9                          # the quote said at least 1 SOL
            await x._simulate_check("AA==", exp, 100, 1.0)
        finally:
            await x.close()

    with mock:
        with pytest.raises(SwapError, match="below the minimum"):
            asyncio.run(go())
