"""Signal lifecycle: the allowed state transitions, enforced in one place.

    DISCOVERED -> EVALUATED -> SIGNALLED -> TRACKING -> COMPLETED | EXPIRED | DATA_UNAVAILABLE
                          \\-> REJECTED  (terminal, unless the event is tracked as a counterfactual)
                                   \\-> TRACKING
    DISCOVERED -> DATA_UNAVAILABLE (no market data at all)

`decision` (signalled | rejected) is kept separately, so a rejected candidate that is tracked for research still
says it was rejected after it moves on to TRACKING / COMPLETED.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.intel.models import State

ALLOWED: dict[str, tuple[str, ...]] = {
    State.DISCOVERED: (State.EVALUATED, State.DATA_UNAVAILABLE),
    State.EVALUATED: (State.SIGNALLED, State.REJECTED),
    State.SIGNALLED: (State.TRACKING, State.DATA_UNAVAILABLE),
    State.REJECTED: (State.TRACKING,),
    State.TRACKING: (State.COMPLETED, State.EXPIRED, State.DATA_UNAVAILABLE),
    State.COMPLETED: (),
    State.EXPIRED: (),
    State.DATA_UNAVAILABLE: (),
}


class TransitionError(ValueError):
    pass


def transition(event: Any, new_state: str, at: datetime, reason: str = "") -> None:
    """Move `event` (anything with .state and .state_history) to `new_state`, or raise."""
    if new_state not in ALLOWED.get(event.state, ()):
        raise TransitionError(f"{event.state} -> {new_state} is not allowed")
    event.state = new_state
    event.state_history = [*(event.state_history or []),
                           {"state": new_state, "at": at.isoformat(), "reason": reason}]


def path(states: list[str], at: datetime, reasons: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Validated history for a new event that walks through several states at once."""
    out = [{"state": states[0], "at": at.isoformat(), "reason": (reasons or {}).get(states[0], "")}]
    for a, b in zip(states, states[1:]):
        if b not in ALLOWED[a]:
            raise TransitionError(f"{a} -> {b} is not allowed")
        out.append({"state": b, "at": at.isoformat(), "reason": (reasons or {}).get(b, "")})
    return out
