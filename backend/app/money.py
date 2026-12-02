"""Exact money arithmetic (audit, financial precision).

Blockchain amounts are integers in base units (lamports, raw token units, wei); conversions go through Decimal built
from the number's shortest text form, so 0.1 SOL is exactly 100_000_000 lamports. Bills and other accounting
amounts are rounded to cents half-up (Python's round() rounds half-to-even on binary floats: round(2.675, 2) = 2.67).
The database still stores USD as Float for existing columns (see docs/security/SECURITY_ARCHITECTURE.md, migration
plan); every value written by billing is a whole number of cents.
"""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

LAMPORTS_PER_SOL = 1_000_000_000
CENT = Decimal("0.01")


def dec(v: Any) -> Decimal:
    """A finite Decimal from an int, float, str or Decimal (floats through their shortest repr)."""
    if isinstance(v, bool) or v is None:
        raise ValueError(f"not an amount: {v!r}")
    try:
        d = v if isinstance(v, Decimal) else Decimal(str(v))
    except InvalidOperation:
        raise ValueError(f"not an amount: {v!r}") from None
    if not d.is_finite():
        raise ValueError(f"not a finite amount: {v!r}")
    return d


def cents(v: Any) -> float:
    """USD rounded to the cent, half up."""
    return float(dec(v).quantize(CENT, rounding=ROUND_HALF_UP))


def sol_to_lamports(sol: Any, rounding: str = ROUND_FLOOR) -> int:
    """Exact lamports for a SOL amount (default rounds down: never send more than asked)."""
    return int((dec(sol) * LAMPORTS_PER_SOL).to_integral_value(rounding=rounding))


def lamports_to_sol(lamports: int) -> Decimal:
    return Decimal(int(lamports)) / LAMPORTS_PER_SOL


def usd_to_lamports(usd: Any, sol_usd: Any, rounding: str = ROUND_CEILING) -> int:
    """Lamports worth `usd` at `sol_usd` per SOL (default rounds up: a bill is never paid short)."""
    price = dec(sol_usd)
    if price <= 0:
        raise ValueError("SOL price must be positive")
    return int((dec(usd) / price * LAMPORTS_PER_SOL).to_integral_value(rounding=rounding))
