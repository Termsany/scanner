"""Well-formed fake swap transactions for tests (shaped like the recorded Jupiter / PumpSwap ones), so code paths
that go through the pre-signing check (app/tx_guard.py) can be exercised offline. Nothing here is ever sent."""

from __future__ import annotations

import base64
import struct

from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.message import MessageV0
from solders.pubkey import Pubkey
from solders.signature import Signature
from solders.transaction import VersionedTransaction

from app.tx_guard import (ANCHOR_BUY, ANCHOR_SELL, COMPUTE_BUDGET, JUP_ROUTE, JUPITER_V6, PUMPSWAP_PROGRAM,
                          TOKEN_PROGRAM, WSOL)



def _pk(s) -> Pubkey:
    return s if isinstance(s, Pubkey) else Pubkey.from_string(str(s))


def _ata(owner: str, mint: str) -> Pubkey:
    from app.pump_tx import ata

    return _pk(ata(owner, mint, TOKEN_PROGRAM))


def _budget() -> list[Instruction]:
    return [Instruction(_pk(COMPUTE_BUDGET), bytes([2]) + struct.pack("<I", 200_000), []),
            Instruction(_pk(COMPUTE_BUDGET), bytes([3]) + struct.pack("<Q", 1_000), [])]


def _unsigned(owner: Pubkey, ixs: list[Instruction]) -> bytes:
    msg = MessageV0.try_compile(owner, ixs, [], Hash.default())
    return bytes(VersionedTransaction.populate(msg, [Signature.default()]))


def jupiter_tx(owner, in_mint: str, out_mint: str, in_amount: int, out_amount: int = 5_000,
               slippage_bps: int = 1_500) -> str:
    """Unsigned Jupiter `route` swap for `owner` (base64), as /swap/v1/swap returns it."""
    owner = _pk(owner)
    me = str(owner)
    jup = _pk(JUPITER_V6)
    data = JUP_ROUTE + struct.pack("<I", 0) + struct.pack("<QQHB", in_amount, out_amount, slippage_bps, 0)
    route = Instruction(jup, data, [
        AccountMeta(_pk(TOKEN_PROGRAM), False, False), AccountMeta(owner, True, False),
        AccountMeta(_ata(me, in_mint), False, True), AccountMeta(_ata(me, out_mint), False, True),
        AccountMeta(jup, False, False), AccountMeta(_pk(out_mint), False, False), AccountMeta(jup, False, False),
        AccountMeta(Pubkey.new_unique(), False, False), AccountMeta(jup, False, False)])
    close = Instruction(_pk(TOKEN_PROGRAM), bytes([9]), [AccountMeta(_ata(me, WSOL), False, True),
                                                         AccountMeta(owner, False, True), AccountMeta(owner, True, False)])
    return base64.b64encode(_unsigned(owner, [*_budget(), route, close])).decode()


def pumpswap_tx(owner, mint: str, side: str, first: int, second: int) -> bytes:
    """Unsigned PumpSwap buy (first = tokens out, second = max SOL in) or sell (first = tokens in, second = min SOL
    out) for `owner`, as PumpPortal's trade-local returns it (raw bytes), in the coin's canonical pool."""
    from app.tx_guard import canonical_pool

    owner = _pk(owner)
    me = str(owner)
    data = (ANCHOR_BUY if side == "buy" else ANCHOR_SELL) + struct.pack("<QQ", first, second)
    swap = Instruction(_pk(PUMPSWAP_PROGRAM), data, [
        AccountMeta(_pk(canonical_pool(mint)), False, True), AccountMeta(owner, True, True),
        AccountMeta(Pubkey.new_unique(), False, False),
        AccountMeta(_pk(mint), False, False), AccountMeta(_pk(WSOL), False, False),
        AccountMeta(_ata(me, mint), False, True), AccountMeta(_ata(me, WSOL), False, True)])
    return _unsigned(owner, [*_budget(), swap])
