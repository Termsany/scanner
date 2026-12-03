"""Pre-signing validation of every Solana swap transaction the bot did not build entirely itself (audit R1).

Jupiter and PumpPortal answer with a complete transaction for our wallet to sign. Signing it blindly would let a
compromised or spoofed answer move anything the wallet holds. Before any such transaction is signed (and again
right before it is broadcast) it is decoded and every top-level instruction is checked against what we asked for:

- structure: legacy or v0 message, exactly one signer, and that signer is our wallet (the fee payer); program ids
  come from the static keys (the runtime forbids loading them from a lookup table); every lookup table is resolved
  (an unresolvable table = refused);
- programs: only Compute Budget, System, SPL Token / Token-2022, Associated Token Account, Jupiter v6 (`route`),
  pump.fun (buy/sell, buy_v2/sell_v2) and PumpSwap (buy/sell), plus LIVE_TX_EXTRA_PROGRAMS. Anything else,
  including PumpPortal's own wrapper program, is refused;
- System: only Transfer, and only (a) to our own wrapped-SOL account, at most the amount we may spend (buys),
  (b) to a Helius Sender tip account, at most the configured tip, (c) to PumpPortal's fee account, at most
  PUMPPORTAL_FEE_MAX_PCT of the trade;
- SPL Token: only SyncNative and CloseAccount of our own wrapped-SOL account back to us. Transfer, Approve,
  SetAuthority, Burn, MintTo, any other close: refused;
- Associated Token Account: creates only our own accounts (payer and wallet = us), at most LIVE_TX_MAX_ATA_CREATES;
- Compute Budget: priority fee (price x limit) at most LIVE_TX_MAX_PRIORITY_FEE_SOL;
- the swap instruction itself: our wallet as the user / authority, our own token accounts for the coin and for
  wrapped SOL, the coin we asked for, the amount we asked for (sell: at most the tokens we asked to sell), a spend
  limit within our slippage (buy), a non-zero minimum output (sell), and no Jupiter platform fee;
- the minimum output (H1): Jupiter's on-chain minimum (quoted out x (1 - slippage)) must reach the minimum of the
  quote we evaluated, and a pump.fun / PumpSwap sell's minimum SOL out must reach TxExpect.min_out when set;
- the market (H1): a pump.fun trade must use the coin's own bonding curve, and a PumpSwap trade the coin's
  canonical pool (index 0, created by pump.fun's pool authority), not a pool someone else made for the coin.

Simulation (balance changes) runs after this as a second, independent check; it never replaces it. Anything that
can't be checked raises TxRejected: the caller does not sign or send (fail closed).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Any, Callable

COMPUTE_BUDGET = "ComputeBudget111111111111111111111111111111"
SYSTEM_PROGRAM = "11111111111111111111111111111111"
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
ATA_PROGRAM = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
JUPITER_V6 = "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4"
PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMPSWAP_PROGRAM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
PUMPPORTAL_FEE_ACCOUNT = "7FeFBYbewCqXG7LP6gC8Fnqzk7hmQFMtntXVRqnXi4g6"
WSOL = "So11111111111111111111111111111111111111112"
TOKEN_PROGRAMS = (TOKEN_PROGRAM, TOKEN_2022_PROGRAM)

JUP_ROUTE = bytes([229, 23, 203, 151, 122, 227, 173, 42])           # route(route_plan, in, quoted_out, slip, fee)
ANCHOR_BUY = bytes([102, 6, 61, 18, 1, 218, 235, 234])               # pump.fun buy / PumpSwap buy
ANCHOR_SELL = bytes([51, 230, 133, 164, 1, 127, 131, 173])           # pump.fun sell / PumpSwap sell
PUMP_BUY_V2 = bytes([184, 23, 238, 97, 103, 197, 211, 61])
PUMP_SELL_V2 = bytes([93, 246, 130, 60, 231, 233, 64, 178])
MAX_CU_LIMIT = 1_400_000


class TxRejected(Exception):
    """The transaction does not match what we asked for: it is not signed and not sent."""


@dataclass
class TxExpect:
    """What we asked the builder for.

    side "buy": spend at most `max_in` lamports of SOL for `mint`. side "sell": sell at most `max_in` raw tokens of
    `mint` for SOL. `source`: "jupiter" | "pumpportal" | "local" (who built it; only PumpPortal may charge its fee).
    `in_amount`: the exact input we asked for, when the builder is expected to use exactly that (Jupiter).
    """

    side: str
    mint: str
    max_in: int
    source: str
    in_amount: int | None = None
    max_slippage_bps: int = 5_000
    fee_ref_lamports: int | None = None     # the trade's SOL size, for PumpPortal's fee cap
    # The least output we accept, in raw units of what we receive (buy: tokens, sell: lamports). Jupiter: the
    # quote's otherAmountThreshold; a PumpPortal sell: from its simulation. A built swap whose on-chain minimum is
    # below it is refused (audit follow-up H1: a spoofed builder answer could otherwise set the minimum to ~0).
    min_out: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class TxLimits:
    max_priority_fee_lamports: int
    max_tip_lamports: int
    pumpportal_fee_max_pct: float = 1.0
    max_ata_creates: int = 4
    extra_programs: tuple[str, ...] = ()
    tip_accounts: tuple[str, ...] = ()

    @classmethod
    def from_settings(cls, s: Any) -> "TxLimits":
        from app.live import LAMPORTS, SENDER_TIP_ACCOUNTS

        configured = max(int(s.live_priority_fee_lamports), int(s.live_direct_priority_fee_sol * LAMPORTS))
        return cls(max_priority_fee_lamports=max(int(s.live_tx_max_priority_fee_sol * LAMPORTS), 2 * configured),
                   max_tip_lamports=int(s.live_sender_tip_sol * LAMPORTS * 2) + 1,
                   pumpportal_fee_max_pct=float(s.pumpportal_fee_max_pct),
                   max_ata_creates=int(s.live_tx_max_ata_creates),
                   extra_programs=tuple(s.live_tx_extra_programs or ()),
                   tip_accounts=tuple(SENDER_TIP_ACCOUNTS))


def _ata(owner: str, mint: str, program: str) -> str:
    from app.pump_tx import ata

    return ata(owner, mint, program)


def _atas(owner: str, mint: str) -> set[str]:
    return {_ata(owner, mint, p) for p in TOKEN_PROGRAMS}


def _curve(mint: str) -> str:
    from app.pump_tx import curve_address

    return curve_address(mint)


def canonical_pool(mint: str) -> str:
    """The PumpSwap pool pump.fun creates when a coin graduates: seeds ["pool", index 0, creator = pump.fun's
    pool authority for the coin, base mint, WSOL]. Anyone can create other pools for a coin; we never trade in them."""
    from app.pump_tx import _pk, pda

    auth = pda(PUMP_PROGRAM, b"pool-authority", bytes(_pk(mint)))
    return pda(PUMPSWAP_PROGRAM, b"pool", struct.pack("<H", 0), bytes(_pk(auth)), bytes(_pk(mint)), bytes(_pk(WSOL)))


def _u64(data: bytes, off: int) -> int:
    if len(data) < off + 8:
        raise TxRejected("instruction data too short")
    return struct.unpack_from("<Q", data, off)[0]


@dataclass
class _Ix:
    program: str
    data: bytes
    accounts: list[str]


def decode(message: Any, owner: str, lookup: Callable[[str], list[str] | None]) -> list[_Ix]:
    """Top-level instructions with every account resolved. `lookup(table) -> addresses or None`."""
    from solders.message import Message, MessageV0

    if not isinstance(message, (Message, MessageV0)):
        raise TxRejected("unknown message type")
    h = message.header
    static = [str(k) for k in message.account_keys]
    if h.num_required_signatures != 1:
        raise TxRejected(f"{h.num_required_signatures} signers required: only our wallet may sign")
    if not static or static[0] != owner:
        raise TxRejected("fee payer is not our wallet")
    loaded_w: list[str] = []
    loaded_r: list[str] = []
    for lk in getattr(message, "address_table_lookups", None) or []:
        addrs = lookup(str(lk.account_key))
        if addrs is None:
            raise TxRejected(f"lookup table {str(lk.account_key)[:8]} could not be resolved")
        try:
            loaded_w += [addrs[i] for i in bytes(lk.writable_indexes)]
            loaded_r += [addrs[i] for i in bytes(lk.readonly_indexes)]
        except IndexError:
            raise TxRejected("lookup table index out of range") from None
    keys = static + loaded_w + loaded_r
    out = []
    for ci in message.instructions:
        if ci.program_id_index >= len(static):
            raise TxRejected("program id loaded from a lookup table")
        try:
            accs = [keys[i] for i in bytes(ci.accounts)]
        except IndexError:
            raise TxRejected("account index out of range") from None
        out.append(_Ix(static[ci.program_id_index], bytes(ci.data), accs))
    if not out:
        raise TxRejected("empty transaction")
    return out


def validate(message: Any, owner: str, expect: TxExpect, limits: TxLimits,
             lookup: Callable[[str], list[str] | None]) -> dict[str, Any]:
    """Check the message against `expect`. Returns a summary; raises TxRejected on anything unexpected."""
    if expect.side not in ("buy", "sell") or expect.max_in <= 0:
        raise TxRejected("no valid expectation for this transaction")
    ixs = decode(message, owner, lookup)
    mint = expect.mint
    wsol_atas = _atas(owner, WSOL)
    coin_atas = _atas(owner, mint)
    allowed = {COMPUTE_BUDGET, SYSTEM_PROGRAM, *TOKEN_PROGRAMS, ATA_PROGRAM, JUPITER_V6, PUMP_PROGRAM,
               PUMPSWAP_PROGRAM, *limits.extra_programs}
    cu_limit, cu_price, swaps, ata_creates, wrapped = 200_000 * len(ixs), 0, 0, 0, 0
    fee_paid, tip_paid, sol_size = 0, 0, 0
    for ix in ixs:
        p, d, a = ix.program, ix.data, ix.accounts
        if p not in allowed:
            raise TxRejected(f"program {p[:8]} is not allowed")
        if p == COMPUTE_BUDGET:
            if not d:
                raise TxRejected("empty compute budget instruction")
            if d[0] == 2 and len(d) >= 5:
                cu_limit = struct.unpack_from("<I", d, 1)[0]
            elif d[0] == 3 and len(d) >= 9:
                cu_price = struct.unpack_from("<Q", d, 1)[0]
            elif d[0] not in (1, 4):
                raise TxRejected(f"compute budget instruction {d[0]} not allowed")
        elif p == SYSTEM_PROGRAM:
            if len(d) != 12 or struct.unpack_from("<I", d, 0)[0] != 2 or len(a) != 2:
                raise TxRejected("only plain SOL transfers are allowed from the System program")
            src, dst, lamports = a[0], a[1], _u64(d, 4)
            if src != owner:
                raise TxRejected("transfer from another account")
            if dst in wsol_atas and expect.side == "buy":
                wrapped += lamports
            elif dst in limits.tip_accounts:
                tip_paid += lamports
            elif dst == PUMPPORTAL_FEE_ACCOUNT and expect.source == "pumpportal":
                fee_paid += lamports
            else:
                raise TxRejected(f"SOL transfer to {dst[:8]} is not allowed")
        elif p in TOKEN_PROGRAMS:
            if not d:
                raise TxRejected("empty token instruction")
            if d[0] == 17:                                   # SyncNative
                if len(a) != 1 or a[0] not in wsol_atas:
                    raise TxRejected("SyncNative on an account that is not our wrapped SOL")
            elif d[0] == 9:                                  # CloseAccount(account, destination, authority)
                if len(a) < 3 or a[0] not in wsol_atas or a[1] != owner or a[2] != owner:
                    raise TxRejected("CloseAccount other than our wrapped SOL back to us")
            else:
                raise TxRejected(f"token instruction {d[0]} not allowed (transfer / approve / authority / burn)")
        elif p == ATA_PROGRAM:
            if d not in (b"", b"\x00", b"\x01") or len(a) < 6:
                raise TxRejected("unknown associated token instruction")
            payer, acct, wallet, amint, tprog = a[0], a[1], a[2], a[3], a[5]
            if payer != owner or wallet != owner or tprog not in TOKEN_PROGRAMS or acct != _ata(owner, amint, tprog):
                raise TxRejected("creates a token account that is not ours")
            ata_creates += 1
        elif p == JUPITER_V6:
            swaps += 1
            sol_size = _check_jupiter(d, a, owner, expect, coin_atas, wsol_atas)
        elif p in (PUMP_PROGRAM, PUMPSWAP_PROGRAM):
            swaps += 1
            sol_size = _check_pump(p, d, a, owner, expect, coin_atas, wsol_atas)
        # extra programs (LIVE_TX_EXTRA_PROGRAMS): allowed as the operator configured them, unchecked
    if swaps != 1:
        raise TxRejected(f"{swaps} swap instructions (exactly one expected)")
    if ata_creates > limits.max_ata_creates:
        raise TxRejected(f"{ata_creates} token accounts created (max {limits.max_ata_creates})")
    if not 0 < cu_limit <= MAX_CU_LIMIT:
        raise TxRejected("compute unit limit out of range")
    priority = cu_price * cu_limit // 1_000_000
    if priority > limits.max_priority_fee_lamports:
        raise TxRejected(f"priority fee {priority} lamports over the limit {limits.max_priority_fee_lamports}")
    if wrapped > expect.max_in:
        raise TxRejected(f"wraps {wrapped} lamports, more than the {expect.max_in} we may spend")
    if tip_paid > limits.max_tip_lamports:
        raise TxRejected(f"tip {tip_paid} lamports over the limit")
    if fee_paid:
        # the trade's SOL size: what we asked to spend (buy), or the sell's expected output (its minimum output
        # before slippage, read from the swap instruction itself)
        ref = expect.fee_ref_lamports or sol_size
        if fee_paid > ref * limits.pumpportal_fee_max_pct / 100 + 1:
            raise TxRejected(f"PumpPortal fee {fee_paid} lamports over {limits.pumpportal_fee_max_pct}% of the trade")
    return {"instructions": len(ixs), "priority_lamports": priority, "wrapped": wrapped, "tip": tip_paid,
            "fee": fee_paid, "ata_creates": ata_creates}


def _check_jupiter(d: bytes, a: list[str], owner: str, e: TxExpect, coin_atas: set[str],
                   wsol_atas: set[str]) -> int:
    """Jupiter v6 `route`: accounts [token_program, user_transfer_authority, user_source, user_destination,
    destination (or the program id = none), destination_mint, platform_fee_account, event_authority, program, ...];
    args end with in_amount u64, quoted_out_amount u64, slippage_bps u16, platform_fee_bps u8."""
    if d[:8] != JUP_ROUTE:
        raise TxRejected("Jupiter instruction other than route")
    if len(d) < 8 + 4 + 19 or len(a) < 9:
        raise TxRejected("Jupiter route too short")
    in_amount, quoted_out, slip, fee_bps = struct.unpack_from("<QQHB", d, len(d) - 19)
    if a[1] != owner:
        raise TxRejected("Jupiter route authority is not our wallet")
    src, dst, dest_opt, dest_mint = a[2], a[3], a[4], a[5]
    want_src, want_dst, want_mint = ((wsol_atas, coin_atas, e.mint) if e.side == "buy" else
                                     (coin_atas, wsol_atas, WSOL))
    if src not in want_src or dst not in want_dst or dest_mint != want_mint:
        raise TxRejected("Jupiter route moves other accounts or another coin")
    if dest_opt not in (JUPITER_V6, dst):
        raise TxRejected("Jupiter route pays out to another account")
    if fee_bps != 0:
        raise TxRejected("Jupiter route takes a platform fee")
    if not 0 < in_amount <= e.max_in or (e.in_amount is not None and in_amount != e.in_amount):
        raise TxRejected(f"Jupiter route input {in_amount}, asked {e.in_amount or e.max_in}")
    if quoted_out <= 0 or slip > e.max_slippage_bps:
        raise TxRejected(f"Jupiter route slippage {slip} bps / quoted out {quoted_out}")
    if e.min_out is not None:
        floor = quoted_out * (10_000 - slip) // 10_000
        if floor < e.min_out - max(1, e.min_out // 1_000):          # 0.1 % for rounding only
            raise TxRejected(f"Jupiter route minimum output {floor} is below the quote's minimum {e.min_out}")
    return in_amount if e.side == "buy" else quoted_out


def _check_pump(p: str, d: bytes, a: list[str], owner: str, e: TxExpect, coin_atas: set[str],
                wsol_atas: set[str]) -> int:
    disc = d[:8]
    if p == PUMPSWAP_PROGRAM:
        # PumpSwap buy / sell: [pool, user, global_config, base_mint, quote_mint, user_base, user_quote, ...]
        if disc not in (ANCHOR_BUY, ANCHOR_SELL) or len(a) < 7:
            raise TxRejected("PumpSwap instruction other than buy / sell")
        if (a[1] != owner or a[3] != e.mint or a[4] != WSOL or a[5] not in coin_atas or a[6] not in wsol_atas):
            raise TxRejected("PumpSwap trade for another wallet, coin or token accounts")
        if a[0] != canonical_pool(e.mint):
            raise TxRejected("PumpSwap trade in a pool other than the coin's canonical pool")
        is_buy = disc == ANCHOR_BUY
        first, second = _u64(d, 8), _u64(d, 16)
    elif disc in (PUMP_BUY_V2, PUMP_SELL_V2):
        # pump.fun buy_v2 / sell_v2 (our own builder): base_mint 1, quote_mint 2, user 13, associated_base_user 14
        if len(a) < 16 or a[1] != e.mint or a[2] != WSOL or a[13] != owner or a[14] not in coin_atas:
            raise TxRejected("pump.fun v2 trade for another wallet, coin or token account")
        if a[10] != _curve(e.mint):
            raise TxRejected("pump.fun trade on another bonding curve")
        is_buy = disc == PUMP_BUY_V2
        first, second = _u64(d, 8), _u64(d, 16)
    elif disc in (ANCHOR_BUY, ANCHOR_SELL):
        # pump.fun buy / sell: [global, fee_recipient, mint, bonding_curve, assoc_bonding_curve, assoc_user, user, ...]
        if len(a) < 7 or a[2] != e.mint or a[5] not in coin_atas or a[6] != owner:
            raise TxRejected("pump.fun trade for another wallet, coin or token account")
        if a[3] != _curve(e.mint):
            raise TxRejected("pump.fun trade on another bonding curve")
        is_buy = disc == ANCHOR_BUY
        first, second = _u64(d, 8), _u64(d, 16)
    else:
        raise TxRejected("pump.fun instruction other than buy / sell")
    if is_buy != (e.side == "buy"):
        raise TxRejected("the transaction trades the other way")
    if is_buy:       # first = tokens out, second = max SOL in
        if first <= 0 or not 0 < second <= e.max_in:
            raise TxRejected(f"buy may spend {second} lamports, more than the {e.max_in} allowed")
    else:            # first = tokens in, second = min SOL out
        if not 0 < first <= e.max_in:
            raise TxRejected(f"sells {first} tokens, asked at most {e.max_in}")
        if second <= 0:
            raise TxRejected("sell has no minimum output (no slippage protection)")
        if e.min_out is not None and second < e.min_out:
            raise TxRejected(f"sell minimum output {second} lamports is below the {e.min_out} expected")
        return second * 10_000 // max(10_000 - e.max_slippage_bps, 1)
    return second
