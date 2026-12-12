"""A take-profit and a stop of its own for one open Ethereum trade (owner's request 2026-12-12).

Kept in tracker_cursors as eth:target:<position id> = {"tp_pct": .., "sl_pct": ..}; a field left out = the trader's
general setting (eth_settings). Both are % of the trade's cost, the trader's own measure: a sale's value after gas,
plus anything already sold, against what was paid. The dashboard also takes a price per token and turns it into
this %. A stop above 0 locks in a profit.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select

from app.models import TrackerCursor

PREFIX = "eth:target:"
TP_RANGE = (1.0, 10_000.0)
SL_RANGE = (-99.0, 1_000.0)


class TargetError(ValueError):
    pass


def key(position_id: int) -> str:
    return f"{PREFIX}{position_id}"


async def stored(session) -> dict[int, dict[str, float]]:
    """{position id: its own target / stop}, for every trade that has one."""
    rows = (await session.execute(select(TrackerCursor).where(TrackerCursor.key.like(PREFIX + "%")))).scalars().all()
    out: dict[int, dict[str, float]] = {}
    for r in rows:
        try:
            out[int(r.key[len(PREFIX):])] = {k: float(v) for k, v in json.loads(r.value or "{}").items()
                                             if k in ("tp_pct", "sl_pct") and v is not None}
        except (ValueError, TypeError):
            continue
    return out


def check(tp_pct: float | None, sl_pct: float | None, tp_default: float, sl_default: float) -> dict[str, float]:
    chosen: dict[str, float] = {}
    if tp_pct is not None:
        if not TP_RANGE[0] <= tp_pct <= TP_RANGE[1]:
            raise TargetError(f"Take profit must be between +{TP_RANGE[0]:g}% and +{TP_RANGE[1]:g}%")
        chosen["tp_pct"] = float(tp_pct)
    if sl_pct is not None:
        if not SL_RANGE[0] <= sl_pct <= SL_RANGE[1]:
            raise TargetError(f"Stop must be between {SL_RANGE[0]:g}% and +{SL_RANGE[1]:g}%")
        chosen["sl_pct"] = float(sl_pct)
    if chosen.get("sl_pct", sl_default) >= chosen.get("tp_pct", tp_default):
        raise TargetError("The stop must be below the take profit")
    return chosen


async def save(session, position_id: int, chosen: dict[str, float]) -> None:
    row = await session.get(TrackerCursor, key(position_id))
    if not chosen:
        if row is not None:
            await session.delete(row)
        return
    if row is None:
        session.add(TrackerCursor(key=key(position_id), value=json.dumps(chosen)))
    else:
        row.value = json.dumps(chosen)


def levels(position_id: int, own: dict[int, dict[str, Any]], tp_default: float, sl_default: float) -> tuple[float, float]:
    mine = own.get(position_id) or {}
    return mine.get("tp_pct", tp_default), mine.get("sl_pct", sl_default)
