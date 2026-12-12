"""Coins the owner bought by hand into the Ethereum trader's wallet (user's request 2026-12-12, ASTERINU).

When the wallet holds more of a coin than the bot's open position, the owner chooses on the dashboard:
  adopt     the extra coins join the position (their cost too): target and stop then apply to the whole amount;
  separate  the bot keeps selling only its own amount; the extra stays the owner's and is only shown.
The choice is kept in tracker_cursors (eth:extra:<position id>). The bot always sells tokens_raw, never the wallet's
whole balance, so "separate" needs nothing more from the trader.
"""

from __future__ import annotations

import json
from typing import Any

from app.models import LivePosition, TrackerCursor


def key(position_id: int) -> str:
    return f"eth:extra:{position_id}"


async def choice(session, position_id: int) -> dict[str, Any]:
    row = await session.get(TrackerCursor, key(position_id))
    try:
        return json.loads(row.value) if row is not None and row.value else {}
    except ValueError:
        return {}


async def remember(session, position_id: int, value: dict[str, Any]) -> None:
    row = await session.get(TrackerCursor, key(position_id))
    if row is None:
        session.add(TrackerCursor(key=key(position_id), value=json.dumps(value)))
    else:
        row.value = json.dumps(value)


async def manual_buys(chain, address: str, token: str, skip: set[str]) -> tuple[float, list[str]]:
    """ETH the wallet spent on `token` in transactions other than `skip` (the bot's own buy, adopted ones), from the
    RPC's transfer history (Alchemy alchemy_getAssetTransfers): ETH sent out minus ETH sent back in the same
    transactions, and those transactions. Raises when the RPC doesn't offer it."""
    def transfers(**kw):
        return chain.rpc("alchemy_getAssetTransfers", [{"fromBlock": "0x0", "withMetadata": False, **kw}])

    got = await transfers(toAddress=address, contractAddresses=[token], category=["erc20"])
    hashes = {t["hash"].lower() for t in (got or {}).get("transfers", [])} - {h.lower() for h in skip if h}
    if not hashes:
        return 0.0, []
    # ETH leaves as a plain transfer, or as an internal one when the swap was sent through a smart account /
    # bundler (the owner's wallet app does that: the transaction's sender is the bundler, not this address)
    out = [await transfers(fromAddress=address, category=["external"]),
           await transfers(fromAddress=address, category=["internal"])]
    back = await transfers(toAddress=address, category=["internal"])

    def total(*answers):
        return sum(float(t.get("value") or 0) for a in answers for t in (a or {}).get("transfers", [])
                   if t["hash"].lower() in hashes)

    spent = total(*out) - total(back)
    return max(spent, 0.0), sorted(hashes)


def adopt(p: LivePosition, extra: int, cost_usd: float, txs: list[str], at: str) -> None:
    """The extra coins join the position, with what they cost."""
    p.tokens_raw = str(int(p.tokens_raw or 0) + extra)
    p.tokens_bought_raw = str(int(p.tokens_bought_raw or 0) + extra)
    p.cost_usd = (p.cost_usd or 0.0) + cost_usd
    p.fills = [*(p.fills or []), {"side": "buy_hand", "tokens_raw": str(extra), "usd": round(cost_usd, 2),
                                  "txs": txs, "at": at, "note": "bought by the owner, added on the dashboard"}]
