"""Last check before anything is signed: one place every buy, sell and withdrawal passes through.

The pages and the engine already apply each account's own limits (entry size, budget, daily loss, chase). This
layer does not replace them: it refuses values that can never be right, whatever path produced them, right before
a transaction is built and signed:

- NaN / Infinity / zero / negative amounts (NaN compares False with everything, so a NaN limit silently turns
  every "is it over the limit?" check into "no");
- an amount above the hard ceiling (RISK_MAX_TRADE_USD, RISK_MAX_WITHDRAW_SOL);
- slippage outside 0 < bps <= RISK_MAX_SLIPPAGE_BPS;
- a price limit that is not a finite positive number.

The ceilings default at or above the largest value the pages accept, so no strategy changes; they only catch the
values that should never have got this far.
"""

from __future__ import annotations

import math
from typing import Any

from pydantic import BaseModel, ConfigDict


class RiskError(ValueError):
    """Refused before signing: nothing was sent."""


class StrictIn(BaseModel):
    """Base for request bodies: NaN and Infinity are refused at the door (JSON parsers accept them)."""

    model_config = ConfigDict(allow_inf_nan=False)


def finite(v: Any) -> bool:
    """A real int or float that is not NaN / Infinity (strings, None and booleans are not amounts)."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def positive(v: Any) -> bool:
    return finite(v) and float(v) > 0


def _settings(s: Any | None):
    if s is None:
        from app.config import get_settings

        s = get_settings()
    return s


def check_buy(usd: Any, max_price: Any = None, slippage_bps: Any = None, s: Any | None = None) -> None:
    s = _settings(s)
    if not positive(usd):
        raise RiskError(f"refused: buy amount {usd!r} is not a positive number")
    if float(usd) > s.risk_max_trade_usd:
        raise RiskError(f"refused: buy of ${float(usd):,.2f} is over the hard limit ${s.risk_max_trade_usd:,.0f}")
    if max_price is not None and not positive(max_price):
        raise RiskError(f"refused: price limit {max_price!r} is not a positive number")
    check_slippage(slippage_bps, s)


def check_sell(tokens_raw: Any) -> None:
    if isinstance(tokens_raw, bool) or not isinstance(tokens_raw, int) or tokens_raw <= 0:
        raise RiskError(f"refused: sell amount {tokens_raw!r} is not a positive whole number of tokens")


def check_slippage(bps: Any, s: Any | None = None) -> None:
    if bps is None:
        return
    s = _settings(s)
    if not finite(bps) or not 0 < float(bps) <= s.risk_max_slippage_bps:
        raise RiskError(f"refused: slippage {bps!r} bps is outside 0..{s.risk_max_slippage_bps}")


def check_transfer(lamports: Any, s: Any | None = None) -> None:
    s = _settings(s)
    if isinstance(lamports, bool) or not isinstance(lamports, int) or lamports <= 0:
        raise RiskError(f"refused: transfer amount {lamports!r} is not a positive whole number of lamports")
    if lamports > s.risk_max_withdraw_sol * 1_000_000_000:
        raise RiskError("refused: transfer is over the hard limit")


def check_account_limits(size_usd: Any, max_open_usd: Any, max_daily_loss_usd: Any) -> str | None:
    """Why an account's limits can't be used for a new buy (None = fine). The engine skips the buy then."""
    for name, v in (("entry size", size_usd), ("trading budget", max_open_usd), ("max daily loss", max_daily_loss_usd)):
        if not positive(v):
            return f"{name} {v!r} is not a positive number"
    return None
