"""Alpha V2 research signal lifecycle (Phase 8, §19). Pure: what happens to a token's signal episode after one
evaluation. Persisting the result is the engine's job; this module only decides.

Statuses
  DETECTED     first evidence worth watching (WATCH / WAIT_FOR_CONFIRMATION)
  CONFIRMED    a DETECTED episode whose evidence firmed up into a candidate (recorded on the way to CANDIDATE)
  CANDIDATE    a SHADOW_ENTRY_CANDIDATE (research only: nothing is bought)
  WAITING      a candidate or confirmed episode that fell back to WATCH / WAIT, or lacks data for now
  EXPIRED      time ran out (signal_ttl_s since creation, or the evidence went stale)          terminal
  INVALIDATED  evidence turned against it: smart-money distribution / phase change, liquidity removal, a new
               security failure, excessive price extension, manipulation, execution route gone     terminal

Rules
* A terminal episode is never reopened. A new episode needs fresh evidence (timing.freshness returns STALE for
  evidence older than the end of the previous episode), and gets the next episode number.
* Every change is a transition with its timestamp and reasons; nothing is rewritten.
* Nothing here can trigger a trade: the output is a label for research tables.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

ACTIVE = ("DETECTED", "CONFIRMED", "CANDIDATE", "WAITING")
TERMINAL = ("EXPIRED", "INVALIDATED")
STATUSES = ACTIVE + TERMINAL
# decisions that end an active episode as INVALIDATED (the evidence turned against it)
INVALIDATING = {"REJECTED_SECURITY": "new security failure", "REJECTED_MANIPULATION": "manipulation evidence",
                "REJECTED_LIQUIDITY": "liquidity removal", "REJECTED_EXECUTION": "execution route disappeared",
                "REJECTED_LATE_ENTRY": "excessive price extension"}
WATCHING = ("WATCH", "WAIT_FOR_CONFIRMATION")


def step(prior: dict[str, Any] | None, *, decision: str, fresh: dict[str, Any], as_of: datetime, ttl_s: float,
         gate_reasons: list[str] | None = None) -> dict[str, Any]:
    """Returns {"action": "none" | "create" | "update", "status", "transitions": [(from, to, reasons)],
    "episode", "expires_at"}. `prior` is the latest episode as of `as_of` (load.load_contexts), or None."""
    reasons = list(gate_reasons or [])[:8]
    state = fresh.get("state")
    status = (prior or {}).get("status")
    if status in ACTIVE:
        tr: list[tuple[str | None, str, list[str]]] = []
        if state == "INVALIDATED":
            tr.append((status, "INVALIDATED", list(fresh.get("reasons") or ["evidence invalidated"])))
        elif decision in INVALIDATING:
            tr.append((status, "INVALIDATED", [INVALIDATING[decision]] + reasons))
        elif fresh.get("expired") or state == "STALE":
            tr.append((status, "EXPIRED", list(fresh.get("reasons") or []) or ["evidence stale"]))
        elif decision == "SHADOW_ENTRY_CANDIDATE":
            if status == "DETECTED":
                tr.append(("DETECTED", "CONFIRMED", ["evidence confirmed"]))
                tr.append(("CONFIRMED", "CANDIDATE", ["shadow entry candidate"]))
            elif status != "CANDIDATE":
                tr.append((status, "CANDIDATE", ["shadow entry candidate"]))
        elif status in ("CANDIDATE", "CONFIRMED"):
            tr.append((status, "WAITING", [f"decision {decision}"] + reasons[:4]))
        if not tr:
            return {"action": "none", "status": status, "transitions": [], "episode": prior.get("episode")}
        return {"action": "update", "status": tr[-1][1], "transitions": tr, "episode": prior.get("episode"),
                "terminal": tr[-1][1] in TERMINAL}
    # no active episode (none yet, or the last one ended): only fresh evidence can start one
    if state not in ("FRESH", "WEAKENING"):
        return {"action": "none", "status": status, "transitions": [], "episode": (prior or {}).get("episode")}
    episode = int((prior or {}).get("episode") or 0) + 1
    expires = as_of + timedelta(seconds=float(ttl_s))
    if decision == "SHADOW_ENTRY_CANDIDATE":
        tr = [(None, "DETECTED", ["first detection"]), ("DETECTED", "CANDIDATE", ["shadow entry candidate"])]
    elif decision in WATCHING:
        tr = [(None, "DETECTED", [f"decision {decision}"] + reasons[:4])]
    else:
        return {"action": "none", "status": status, "transitions": [], "episode": (prior or {}).get("episode")}
    return {"action": "create", "status": tr[-1][1], "transitions": tr, "episode": episode, "expires_at": expires,
            "terminal": False}
