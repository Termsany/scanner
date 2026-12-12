"""The Ethereum signal trader's settings, edited from the dashboard (user's request 2026-12-12).

The server's .env (ETH_TRADE_USD, ETH_MAX_OPEN_USD, ETH_MAX_DAILY_LOSS_USD, ETH_TP_PCT, ETH_SL_PCT) stays the
default; the owner's choices are stored in one tracker_cursors row and win over it. A field left empty goes back to
the default. The trader reads them every step, so a change applies within ETH_CHECK_SECONDS, open trades included
(their target and stop), without a restart.
"""

from __future__ import annotations

import json
from typing import Any

from app.config import Settings
from app.models import TrackerCursor

KEY = "eth:settings"
# field -> (setting, lowest, highest)
FIELDS: dict[str, tuple[str, float, float]] = {
    "trade_usd": ("eth_trade_usd", 5.0, 2_000.0),
    "max_open_usd": ("eth_max_open_usd", 5.0, 20_000.0),
    "max_daily_loss_usd": ("eth_max_daily_loss_usd", 1.0, 20_000.0),
    "tp_pct": ("eth_tp_pct", 5.0, 1_000.0),
    "sl_pct": ("eth_sl_pct", -90.0, -5.0),
}


class SettingsError(ValueError):
    pass


async def stored(session) -> dict[str, float]:
    """The owner's choices only (no defaults); a broken row counts as none."""
    row = await session.get(TrackerCursor, KEY)
    if row is None or not row.value:
        return {}
    try:
        raw = json.loads(row.value)
    except ValueError:
        return {}
    out = {}
    for k, (_, lo, hi) in FIELDS.items():
        v = raw.get(k) if isinstance(raw, dict) else None
        if isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi:
            out[k] = float(v)
    return out


def defaults(base: Settings) -> dict[str, float]:
    return {k: float(getattr(base, name)) for k, (name, _, _) in FIELDS.items()}


def effective(base: Settings, chosen: dict[str, float]) -> Settings:
    """`base` with the owner's choices applied (the trader's self.s)."""
    update = {FIELDS[k][0]: v for k, v in chosen.items() if k in FIELDS}
    return base.model_copy(update=update) if update else base


def check(values: dict[str, Any], base: Settings) -> dict[str, float]:
    """The owner's new choices, validated: None (or absent) = the default. Raises SettingsError."""
    out: dict[str, float] = {}
    for k, (_, lo, hi) in FIELDS.items():
        v = values.get(k)
        if v is None:
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= float(v) <= hi:
            raise SettingsError(f"{k} must be between {lo:g} and {hi:g}")
        out[k] = round(float(v), 2)
    eff = {**defaults(base), **out}
    if eff["max_open_usd"] < eff["trade_usd"]:
        raise SettingsError("max open must be at least one trade")
    return out


async def save(session, chosen: dict[str, float], *, actor: str, ip: str = "") -> None:
    """Store the choices and write who changed what to the audit log (the caller commits)."""
    from app.users import audit

    before = await stored(session)
    row = await session.get(TrackerCursor, KEY)
    value = json.dumps(chosen, sort_keys=True)
    if row is None:
        session.add(TrackerCursor(key=KEY, value=value))
    else:
        row.value = value
    await audit(session, actor, "eth_settings", "eth", {"before": before, "after": chosen}, ip)
