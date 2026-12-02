"""Point-in-time wallet registry: an append-only lifecycle log.

States: DISCOVERED -> OBSERVING -> CANDIDATE -> QUALIFIED -> TRUSTED, with DEGRADED / SUSPENDED / EXCLUDED.
Only QUALIFIED and TRUSTED wallets are eligible to contribute to a signal. The state of a wallet at time t is the
last event with effective_at <= t; an event's effective_at is never earlier than the evidence it used, so a
wallet can never help a historical signal before it became eligible with what was known at the time. Wallets that
leave the registry keep their history (nothing is deleted or rewritten).

Selection-bias rule: a wallet found by looking at tokens that already rallied (V1 auto registry, scout, Birdeye
winners) is `outcome_conditioned`; only its trades opened AFTER it was discovered count as evidence
(forward-only), because the trades that got it discovered were selected for being winners.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.intel.features import key, utc
from app.intel.sm import REGISTRY_VERSION, WALLET_SCORE_VERSION


class S:
    DISCOVERED = "DISCOVERED"
    OBSERVING = "OBSERVING"
    CANDIDATE = "CANDIDATE"
    QUALIFIED = "QUALIFIED"
    TRUSTED = "TRUSTED"
    DEGRADED = "DEGRADED"
    SUSPENDED = "SUSPENDED"
    EXCLUDED = "EXCLUDED"
    ALL = (DISCOVERED, OBSERVING, CANDIDATE, QUALIFIED, TRUSTED, DEGRADED, SUSPENDED, EXCLUDED)
    ELIGIBLE = (QUALIFIED, TRUSTED)


ALLOWED: dict[str, tuple[str, ...]] = {
    S.DISCOVERED: (S.OBSERVING, S.EXCLUDED),
    S.OBSERVING: (S.CANDIDATE, S.SUSPENDED, S.EXCLUDED),
    S.CANDIDATE: (S.QUALIFIED, S.OBSERVING, S.SUSPENDED, S.EXCLUDED),
    S.QUALIFIED: (S.TRUSTED, S.DEGRADED, S.SUSPENDED, S.EXCLUDED),
    S.TRUSTED: (S.DEGRADED, S.SUSPENDED, S.EXCLUDED),
    S.DEGRADED: (S.QUALIFIED, S.OBSERVING, S.SUSPENDED, S.EXCLUDED),
    S.SUSPENDED: (S.OBSERVING, S.EXCLUDED),
    S.EXCLUDED: (),
}

# promotion criteria (criteria_version REGISTRY_VERSION); experimental, documented in SMART_MONEY_V2.md
CANDIDATE_MIN_TRADES = 10
CANDIDATE_MIN_TOKENS = 5
QUALIFIED_MIN_SCORE = 60.0
QUALIFIED_MIN_CONFIDENCE = 0.33       # n >= 10 at K = 20
TRUSTED_MIN_TRADES = 40
TRUSTED_MIN_DAYS = 30
TRUSTED_MIN_SCORE = 65.0
DEGRADE_BELOW = 50.0
SUSPEND_IDLE_DAYS = 45
EXCLUDE_CLASSES = {"market_maker", "arbitrage_bot", "mev_sandwich", "infrastructure", "exchange",
                   "developer_associated"}


class TransitionError(ValueError):
    pass


def check(from_state: str | None, to_state: str) -> None:
    if from_state is None:
        if to_state != S.DISCOVERED:
            raise TransitionError(f"a wallet starts DISCOVERED, not {to_state}")
        return
    if to_state not in ALLOWED.get(from_state, ()):
        raise TransitionError(f"{from_state} -> {to_state} is not allowed")


@dataclass(frozen=True)
class Decision:
    to_state: str
    reason: str


def decide(state: str, m: dict[str, Any], score: dict[str, Any], classes: list[dict[str, Any]],
           as_of: datetime) -> Decision | None:
    """Next state from point-in-time evidence (metrics / score / classification computed as of `as_of`)."""
    bad = [c for c in classes if c.get("label") in EXCLUDE_CLASSES and c.get("confidence") in ("medium", "high")]
    if bad and state != S.EXCLUDED:
        return Decision(S.EXCLUDED, f"classified {bad[0]['label']} ({bad[0]['confidence']}): not a copy target")
    n = int(m.get("closed_trades") or 0)
    toks = int(m.get("independent_tokens") or 0)
    sc = score.get("score")
    conf = float(score.get("confidence") or 0.0)
    last = m.get("last_trade_at")
    idle = (as_of - datetime.fromisoformat(last)).total_seconds() / 86400 if last else None
    if state == S.DISCOVERED and (n > 0 or m.get("open_positions")):
        return Decision(S.OBSERVING, "first reconstructed trade")
    if state in (S.OBSERVING, S.CANDIDATE, S.QUALIFIED, S.TRUSTED) and idle is not None and idle > SUSPEND_IDLE_DAYS:
        return Decision(S.SUSPENDED, f"no closed trade for {idle:.0f} days")
    if state == S.OBSERVING and n >= CANDIDATE_MIN_TRADES and toks >= CANDIDATE_MIN_TOKENS:
        return Decision(S.CANDIDATE, f"{n} closed trades on {toks} tokens")
    if state == S.CANDIDATE:
        ci = m.get("expectancy_ci")
        if sc is not None and sc >= QUALIFIED_MIN_SCORE and conf >= QUALIFIED_MIN_CONFIDENCE and ci and ci[0] > 0:
            return Decision(S.QUALIFIED, f"score {sc} (confidence {conf}), expectancy CI {ci}")
        if sc is not None and sc < DEGRADE_BELOW and conf >= 0.5:
            return Decision(S.OBSERVING, f"score {sc} with confidence {conf}: back to observing")
    if state == S.QUALIFIED:
        if sc is not None and sc < DEGRADE_BELOW:
            return Decision(S.DEGRADED, f"score fell to {sc}")
        if (n >= TRUSTED_MIN_TRADES and (m.get("history_days") or 0) >= TRUSTED_MIN_DAYS and sc is not None
                and sc >= TRUSTED_MIN_SCORE and (m.get("recent_expectancy_pct") or 0) > 0):
            return Decision(S.TRUSTED, f"{n} trades over {m.get('history_days')} days, score {sc}")
    if state == S.TRUSTED and sc is not None and sc < DEGRADE_BELOW:
        return Decision(S.DEGRADED, f"score fell to {sc}")
    if state == S.DEGRADED and sc is not None:
        if sc >= QUALIFIED_MIN_SCORE:
            return Decision(S.QUALIFIED, f"score recovered to {sc}")
        if sc < 40:
            return Decision(S.SUSPENDED, f"score {sc} while degraded")
    if state == S.SUSPENDED and idle is not None and idle < 7:
        return Decision(S.OBSERVING, "trading again")
    return None


def event_row(chain: str, address: str, from_state: str | None, to_state: str, effective_at: datetime, *,
              source: str, reason: str, evidence: dict[str, Any] | None = None,
              evidence_until: datetime | None = None, score_version: str | None = WALLET_SCORE_VERSION) -> dict:
    check(from_state, to_state)
    if evidence_until is not None and effective_at < evidence_until:
        raise TransitionError("an event cannot take effect before the evidence it used (no backdating)")
    return {"event_key": key(chain, address, from_state or "", to_state, effective_at.isoformat(), REGISTRY_VERSION),
            "chain": chain, "address": address, "from_state": from_state, "to_state": to_state,
            "effective_at": effective_at, "evidence_until": evidence_until, "criteria_version": REGISTRY_VERSION,
            "score_version": score_version, "source": source, "reason": reason[:240], "evidence": evidence}


@dataclass(frozen=True)
class Ev:
    to_state: str
    effective_at: datetime


def state_at(events: Iterable[Ev], t: datetime) -> str | None:
    last = None
    for e in sorted(events, key=lambda e: e.effective_at):
        if e.effective_at <= t:
            last = e.to_state
    return last


def intervals(events: Iterable[Ev], states: tuple[str, ...] = S.ELIGIBLE) -> list[tuple[datetime, datetime | None]]:
    """Membership intervals [start, end) during which the wallet was in one of `states`."""
    out: list[tuple[datetime, datetime | None]] = []
    start = None
    for e in sorted(events, key=lambda e: e.effective_at):
        inside = e.to_state in states
        if inside and start is None:
            start = e.effective_at
        elif not inside and start is not None:
            out.append((start, e.effective_at))
            start = None
    if start is not None:
        out.append((start, None))
    return out


async def events_for(session: AsyncSession, chain: str, addresses: list[str] | None = None,
                     until: datetime | None = None) -> dict[str, list[Ev]]:
    from app.intel.sm.models import SmRegistryEvent as R

    q = select(R.address, R.to_state, R.effective_at).where(R.chain == chain)
    if addresses is not None:
        q = q.where(R.address.in_(addresses or ["-"]))
    if until is not None:
        q = q.where(R.effective_at <= until)
    out: dict[str, list[Ev]] = {}
    for a, s, t in (await session.execute(q)).all():
        out.setdefault(a, []).append(Ev(s, utc(t)))
    return out


async def registry_at(session: AsyncSession, chain: str, t: datetime,
                      states: tuple[str, ...] = S.ELIGIBLE) -> set[str]:
    """Wallets in `states` at time t, from events that had taken effect by t."""
    evs = await events_for(session, chain, until=t)
    return {a for a, e in evs.items() if state_at(e, t) in states}


async def transition(session: AsyncSession, w: Any, to_state: str, at: datetime, *, source: str, reason: str,
                     evidence: dict[str, Any] | None = None, evidence_until: datetime | None = None) -> bool:
    """Record a transition for an SmWallet row (append the event, update the cache row)."""
    from app.intel.sm.models import SmRegistryEvent
    from app.intel.store import insert_ignore

    row = event_row(w.chain, w.address, w.state, to_state, at, source=source, reason=reason, evidence=evidence,
                    evidence_until=evidence_until)
    n = await insert_ignore(session, SmRegistryEvent, [row], ["event_key"])
    if n:
        w.state, w.state_since = to_state, at
        if to_state in S.ELIGIBLE and w.first_eligible_at is None:
            w.first_eligible_at = at
    return bool(n)


async def ensure_wallet(session: AsyncSession, chain: str, address: str, *, source: str, observed_at: datetime,
                        outcome_conditioned: bool = False, detail: dict[str, Any] | None = None) -> Any:
    """Create the wallet (DISCOVERED at observed_at) if new. Never moves an existing wallet's first_observed_at."""
    from app.intel.sm.models import SmRegistryEvent, SmWallet
    from app.intel.store import insert_ignore

    q = select(SmWallet).where(SmWallet.chain == chain, SmWallet.address == address)
    w = (await session.execute(q)).scalar_one_or_none()
    if w is not None:
        return w
    # insert-or-ignore: two workers discovering the same wallet at once keep one row and one DISCOVERED event
    new = await insert_ignore(session, SmWallet, [{
        "chain": chain, "address": address, "first_observed_at": observed_at, "first_source": source,
        "outcome_conditioned": outcome_conditioned, "state": S.DISCOVERED, "state_since": observed_at}],
        ["chain", "address"])
    if new:
        await insert_ignore(session, SmRegistryEvent, [event_row(
            chain, address, None, S.DISCOVERED, observed_at, source=source, reason=f"discovered via {source}",
            evidence=detail, score_version=None)], ["event_key"])
    return (await session.execute(q)).scalar_one()


def now() -> datetime:
    return datetime.now(timezone.utc)
