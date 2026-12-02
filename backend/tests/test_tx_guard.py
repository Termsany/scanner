"""Pre-signing transaction check (app/tx_guard.py, audit R1).

Fixtures: tests/fixtures/solana_tx/recorded.json holds UNSIGNED transactions that Jupiter (lite-api swap/v1) and
PumpPortal (trade-local) built on 2026-12-02 for a freshly generated throwaway wallet (`owner`), with the address
lookup tables they use. Nothing was ever signed or sent. Each malicious case below starts from a real transaction
and changes one thing an attacker controlling the builder could change.
"""

import base64
import json
import struct
from pathlib import Path

import pytest
from solders.address_lookup_table_account import AddressLookupTableAccount
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import Message, MessageV0
from solders.pubkey import Pubkey
from solders.system_program import TransferParams, transfer
from solders.transaction import VersionedTransaction

from app.config import Settings
from app.tx_guard import (ATA_PROGRAM, PUMPPORTAL_FEE_ACCOUNT, TOKEN_PROGRAM, WSOL, TxExpect, TxLimits, TxRejected,
                          validate)

DATA = json.loads((Path(__file__).parent / "fixtures" / "solana_tx" / "recorded.json").read_text())
OWNER = DATA["owner"]
ALTS = DATA["alts"]
ATTACKER = str(Keypair().pubkey())
LIMITS = TxLimits.from_settings(Settings())


def lookup(t):
    return ALTS.get(t)


def fx(label):
    return next(f for f in DATA["fixtures"] if f["label"] == label)


def msg_of(f):
    return VersionedTransaction.from_bytes(base64.b64decode(f["tx"])).message


def expect_of(f):
    if f["source"] == "jupiter":
        q = f["quote"]
        if q["inputMint"] == WSOL:
            return TxExpect("buy", q["outputMint"], int(int(q["inAmount"]) * 1.02) + 1, "jupiter")
        return TxExpect("sell", q["inputMint"], int(q["inAmount"]), "jupiter", in_amount=int(q["inAmount"]))
    if f["action"] == "buy":
        want = int(float(f["amount"]) * 1e9)
        return TxExpect("buy", f["mint"], want * 115 // 100 + 1, "pumpportal", fee_ref_lamports=want)
    return TxExpect("sell", f["mint"], int(float(f["amount"]) * 1e6), "pumpportal")


def ok(label):
    f = fx(label)
    return validate(msg_of(f), OWNER, expect_of(f), LIMITS, lookup)


def decompile(m):
    """(instructions, lookup tables) of a v0 message, accounts resolved (as app.live.with_tip does)."""
    static = list(m.account_keys)
    w, r, alts = [], [], []
    for lk in m.address_table_lookups:
        addrs = [Pubkey.from_string(a) for a in ALTS[str(lk.account_key)]]
        w += [addrs[i] for i in bytes(lk.writable_indexes)]
        r += [addrs[i] for i in bytes(lk.readonly_indexes)]
        alts.append(AddressLookupTableAccount(lk.account_key, addrs))
    keys = static + w + r
    h, n = m.header, len(static)

    def writable(i):
        if i < n:
            return i < h.num_required_signatures - h.num_readonly_signed_accounts or \
                h.num_required_signatures <= i < n - h.num_readonly_unsigned_accounts
        return i < n + len(w)

    ixs = [Instruction(keys[ci.program_id_index], bytes(ci.data),
                       [AccountMeta(keys[i], i < h.num_required_signatures, writable(i)) for i in bytes(ci.accounts)])
           for ci in m.instructions]
    return ixs, alts


def rebuild(label, change):
    f = fx(label)
    ixs, alts = decompile(msg_of(f))
    ixs = change(ixs)
    return MessageV0.try_compile(Pubkey.from_string(OWNER), ixs, alts, Hash.default()), expect_of(f)


def refused(label, change, why=""):
    m, e = rebuild(label, change)
    with pytest.raises(TxRejected, match=why):
        validate(m, OWNER, e, LIMITS, lookup)


def _swap_index(ixs, program_prefix):
    return next(i for i, ix in enumerate(ixs) if str(ix.program_id).startswith(program_prefix))


# ---- real transactions pass -----------------------------------------------------------------------------------
@pytest.mark.parametrize("label", [f["label"] for f in DATA["fixtures"]
                                   if f["source"] == "jupiter" or not f["label"].endswith("6Vzq7q")])
def test_recorded_jupiter_and_pumpswap_transactions_pass(label):
    summary = ok(label)
    assert summary["instructions"] >= 4


def test_pumpportal_wrapper_program_is_refused():
    """PumpPortal routes bonding-curve coins through its own program (FAdo9NCw...), whose sell carries a minimum
    output of 0. Not on the allowlist: refused, so that route is off (our own builder and Jupiter remain)."""
    for label in ("pp_buy_6Vzq7q", "pp_sell_6Vzq7q"):
        with pytest.raises(TxRejected, match="not allowed"):
            ok(label)


def test_rebuilding_without_changes_still_passes():
    m, e = rebuild("pp_buy_Gma2G6", lambda ixs: ixs)
    validate(m, OWNER, e, LIMITS, lookup)
    m, e = rebuild("jup_buy_usdt", lambda ixs: ixs)
    validate(m, OWNER, e, LIMITS, lookup)


# ---- what an attacker controlling the builder could add -------------------------------------------------------
def test_extra_sol_transfer_to_an_attacker():
    refused("jup_buy_Gma2G6", lambda ixs: ixs + [transfer(TransferParams(
        from_pubkey=Pubkey.from_string(OWNER), to_pubkey=Pubkey.from_string(ATTACKER), lamports=1))], "not allowed")


def test_token_approve_set_authority_and_transfer_are_refused():
    me, bad = Pubkey.from_string(OWNER), Pubkey.from_string(ATTACKER)
    acct = Pubkey.from_string(ATTACKER)
    approve = Instruction(Pubkey.from_string(TOKEN_PROGRAM), bytes([4]) + struct.pack("<Q", 10**18),
                          [AccountMeta(acct, False, True), AccountMeta(bad, False, False), AccountMeta(me, True, False)])
    set_auth = Instruction(Pubkey.from_string(TOKEN_PROGRAM), bytes([6, 2, 1]) + bytes(bad),
                           [AccountMeta(acct, False, True), AccountMeta(me, True, False)])
    tok_transfer = Instruction(Pubkey.from_string(TOKEN_PROGRAM), bytes([3]) + struct.pack("<Q", 5),
                               [AccountMeta(acct, False, True), AccountMeta(bad, False, True),
                                AccountMeta(me, True, False)])
    for extra in (approve, set_auth, tok_transfer):
        refused("pp_sell_Gma2G6", lambda ixs, x=extra: ixs + [x], "not allowed")


def test_close_account_paying_rent_to_an_attacker():
    def change(ixs):
        i = next(i for i, ix in enumerate(ixs) if str(ix.program_id) == TOKEN_PROGRAM and bytes(ix.data) == b"\x09")
        a = list(ixs[i].accounts)
        a[1] = AccountMeta(Pubkey.from_string(ATTACKER), False, True)
        return ixs[:i] + [Instruction(ixs[i].program_id, ixs[i].data, a)] + ixs[i + 1:]
    refused("jup_sell_Gma2G6", change, "CloseAccount")


def test_jupiter_route_paying_out_to_another_account():
    def change(ixs):
        i = _swap_index(ixs, "JUP6")
        a = list(ixs[i].accounts)
        a[3] = AccountMeta(Pubkey.from_string(ATTACKER), False, True)        # user destination token account
        return ixs[:i] + [Instruction(ixs[i].program_id, ixs[i].data, a)] + ixs[i + 1:]
    refused("jup_buy_Gma2G6", change, "other accounts")


def test_jupiter_platform_fee_amount_and_slippage():
    def patch(label, offset_from_end, value_bytes, why):
        def change(ixs):
            i = _swap_index(ixs, "JUP6")
            d = bytearray(bytes(ixs[i].data))
            d[len(d) - offset_from_end:len(d) - offset_from_end + len(value_bytes)] = value_bytes
            return ixs[:i] + [Instruction(ixs[i].program_id, bytes(d), list(ixs[i].accounts))] + ixs[i + 1:]
        refused(label, change, why)
    patch("jup_buy_Gma2G6", 1, bytes([50]), "platform fee")                      # platform_fee_bps
    patch("jup_buy_Gma2G6", 19, struct.pack("<Q", 10**12), "input")              # in_amount far over ours
    patch("jup_buy_Gma2G6", 3, struct.pack("<H", 9_000), "slippage")             # 90% slippage
    patch("jup_sell_Gma2G6", 19, struct.pack("<Q", 2 * 10**9), "input")          # sells more than asked


def test_pumpswap_buy_spending_more_or_for_another_wallet():
    def spend(ixs):
        i = _swap_index(ixs, "pAMM")
        d = bytearray(bytes(ixs[i].data))
        d[16:24] = struct.pack("<Q", 10**12)                                      # max quote in
        return ixs[:i] + [Instruction(ixs[i].program_id, bytes(d), list(ixs[i].accounts))] + ixs[i + 1:]
    refused("pp_buy_Gma2G6", spend, "may spend")

    def other_user(ixs):
        i = _swap_index(ixs, "pAMM")
        a = list(ixs[i].accounts)
        a[5] = AccountMeta(Pubkey.from_string(ATTACKER), False, True)             # tokens to another account
        return ixs[:i] + [Instruction(ixs[i].program_id, ixs[i].data, a)] + ixs[i + 1:]
    refused("pp_buy_Gma2G6", other_user, "another wallet")


def test_pumpswap_sell_without_minimum_output():
    def zero(ixs):
        i = _swap_index(ixs, "pAMM")
        d = bytearray(bytes(ixs[i].data))
        d[16:24] = struct.pack("<Q", 0)
        return ixs[:i] + [Instruction(ixs[i].program_id, bytes(d), list(ixs[i].accounts))] + ixs[i + 1:]
    refused("pp_sell_Gma2G6", zero, "minimum output")


def test_wrapping_more_sol_than_we_may_spend():
    def wrap_more(ixs):
        i = next(i for i, ix in enumerate(ixs) if str(ix.program_id) == "11111111111111111111111111111111")
        a = list(ixs[i].accounts)
        return ixs[:i] + [transfer(TransferParams(from_pubkey=a[0].pubkey, to_pubkey=a[1].pubkey,
                                                  lamports=10**11))] + ixs[i + 1:]
    refused("pp_buy_Gma2G6", wrap_more, "wraps")


def test_pumpportal_fee_over_the_cap():
    def fee(ixs):
        i = max(i for i, ix in enumerate(ixs) if str(ix.program_id) == "11111111111111111111111111111111")
        return ixs[:i] + [transfer(TransferParams(from_pubkey=Pubkey.from_string(OWNER),
                                                  to_pubkey=Pubkey.from_string(PUMPPORTAL_FEE_ACCOUNT),
                                                  lamports=5_000_000))] + ixs[i + 1:]   # 10% of a 0.05 SOL buy
    refused("pp_buy_Gma2G6", fee, "PumpPortal fee")


def test_pumpportal_fee_only_on_pumpportal_transactions():
    refused("jup_buy_Gma2G6", lambda ixs: ixs + [transfer(TransferParams(
        from_pubkey=Pubkey.from_string(OWNER), to_pubkey=Pubkey.from_string(PUMPPORTAL_FEE_ACCOUNT),
        lamports=1000))], "not allowed")


def test_priority_fee_over_the_cap():
    def fee(ixs):
        i = next(i for i, ix in enumerate(ixs) if bytes(ix.data)[:1] == b"\x03"
                 and str(ix.program_id).startswith("ComputeBudget"))
        new = Instruction(ixs[i].program_id, bytes([3]) + struct.pack("<Q", 10**9), [])   # 1,000 lamports per CU
        return ixs[:i] + [new] + ixs[i + 1:]
    refused("jup_buy_Gma2G6", fee, "priority fee")


def test_unknown_program_and_wrong_coin_or_direction():
    refused("jup_buy_Gma2G6", lambda ixs: ixs + [Instruction(Pubkey.from_string(ATTACKER), b"\x00", [])],
            "not allowed")
    f = fx("pp_buy_Gma2G6")
    e = expect_of(f)
    with pytest.raises(TxRejected):
        validate(msg_of(f), OWNER, TxExpect("buy", WSOL[:-1] + "3", e.max_in, "pumpportal"), LIMITS, lookup)
    with pytest.raises(TxRejected):
        validate(msg_of(f), OWNER, TxExpect("sell", e.mint, 10**12, "pumpportal"), LIMITS, lookup)


def test_create_token_account_for_someone_else():
    def other(ixs):
        i = next(i for i, ix in enumerate(ixs) if str(ix.program_id) == ATA_PROGRAM)
        a = list(ixs[i].accounts)
        a[2] = AccountMeta(Pubkey.from_string(ATTACKER), False, False)
        return ixs[:i] + [Instruction(ixs[i].program_id, ixs[i].data, a)] + ixs[i + 1:]
    refused("pp_buy_Gma2G6", other, "not ours")


def test_structure_two_signers_other_payer_unresolved_table_no_expectation():
    f = fx("jup_buy_usdt")
    m, e = msg_of(f), expect_of(f)
    with pytest.raises(TxRejected, match="fee payer"):
        validate(m, ATTACKER, e, LIMITS, lookup)
    with pytest.raises(TxRejected, match="lookup table"):
        validate(m, OWNER, e, LIMITS, lambda t: None)
    with pytest.raises(TxRejected):
        validate(m, OWNER, TxExpect("buy", e.mint, 0, "jupiter"), LIMITS, lookup)
    second = Keypair().pubkey()
    ixs, alts = decompile(m)
    ixs.append(transfer(TransferParams(from_pubkey=second, to_pubkey=Pubkey.from_string(OWNER), lamports=1)))
    m2 = MessageV0.try_compile(Pubkey.from_string(OWNER), ixs, alts, Hash.default())
    with pytest.raises(TxRejected, match="signers"):
        validate(m2, OWNER, e, LIMITS, lookup)


def test_legacy_messages_are_decoded_and_checked_the_same_way():
    """A legacy message with the same instructions passes; with an extra transfer it is refused."""
    f = fx("pp_sell_Gma2G6")
    ixs, _ = decompile(msg_of(f))
    legacy = Message.new_with_blockhash(ixs, Pubkey.from_string(OWNER), Hash.default())
    validate(legacy, OWNER, expect_of(f), LIMITS, lookup)
    bad = Message.new_with_blockhash(ixs + [transfer(TransferParams(
        from_pubkey=Pubkey.from_string(OWNER), to_pubkey=Pubkey.from_string(ATTACKER), lamports=1))],
        Pubkey.from_string(OWNER), Hash.default())
    with pytest.raises(TxRejected):
        validate(bad, OWNER, expect_of(f), LIMITS, lookup)


def test_our_own_pump_transactions_pass():
    from app import pump_tx
    from app.live import SENDER_TIP_ACCOUNTS  # noqa: F401
    from app.pump_tx import Curve

    kp = Keypair()
    me, mint = str(kp.pubkey()), "ByCUjGx4FkhK7ac8Vdqzb41yScUtvG78GBYSXKsMpump"
    creator = str(Keypair().pubkey())
    curve = Curve(1_000_000_000_000_000, 30_000_000_000, 800_000_000_000_000, 1_000_000_000, False, creator,
                  False, None)
    raw, _, _ = pump_tx.build_buy(kp, mint, curve, TOKEN_PROGRAM, 50_000_000, 1500, 0.0005, str(Hash.default()), 50_000)
    m = VersionedTransaction.from_bytes(raw).message
    validate(m, me, TxExpect("buy", mint, 50_000_000 * 11_500 // 10_000 + 1, "local"), LIMITS, lookup)
    with pytest.raises(TxRejected):
        validate(m, me, TxExpect("buy", mint, 40_000_000, "local"), LIMITS, lookup)       # spend over the limit
    raw, _, _ = pump_tx.build_sell(kp, mint, curve, TOKEN_PROGRAM, 10**9, 1500, 0.0005, str(Hash.default()))
    validate(VersionedTransaction.from_bytes(raw).message, me, TxExpect("sell", mint, 10**9, "local"), LIMITS,
             lookup)
