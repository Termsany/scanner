"""Budget-aware wallet discovery that does not start from winners.

The universe is drawn from ALL candidates the scanner observed (signalled or rejected, later winners or losers),
sampled by a hash of the token address, before anyone knows how the token will do:
  holder_snapshot  top holders in the token's security report as it was fetched at the time
  early_buyer      first buyers of a sampled new token (on-chain, budgeted; off unless a fetcher is configured)
  v1_registry      wallets from the V1 registry / scout / Birdeye (marked outcome_conditioned: they were picked
                   from rallies, so only their trades after discovery count as evidence)
Excluded: Sirb's own trading accounts, infrastructure (programs, pool authorities, burn), contracts.
Caps: INTEL_SM_DISCOVERY_MAX_PER_RUN new wallets per run, INTEL_SM_DISCOVERY_PER_TOKEN per token.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.intel.features import key, utc
from app.intel.sm.graph import infra_set

EarlyFetch = Callable[[str, str], Awaitable[list[tuple[str, datetime]]]]


def sampled_token(token: str, rate: float, salt: str = "sm-disc") -> bool:
    """Deterministic, outcome-blind sample: depends only on the address."""
    if rate >= 1:
        return True
    h = int(hashlib.sha256(f"{salt}|{token}".encode()).hexdigest()[:8], 16)
    return h / 0xFFFFFFFF < rate


def select_tokens(observations: Sequence[tuple[str, str]], rate: float, limit: int) -> list[tuple[str, str]]:
    """(chain, token) pairs, de-duplicated, sampled by hash, in a stable order. Never looks at outcomes."""
    seen = set()
    out = []
    for chain, tok in observations:
        if (chain, tok) in seen:
            continue
        seen.add((chain, tok))
        if sampled_token(tok, rate):
            out.append((chain, tok))
    out.sort(key=lambda x: hashlib.sha256(f"{x[0]}|{x[1]}".encode()).hexdigest())
    return out[:limit]


async def own_wallets(session: AsyncSession) -> set[str]:
    from app.models import TradingAccount

    return {p for (p,) in (await session.execute(select(TradingAccount.pubkey))).all() if p}


async def discover(session: AsyncSession, settings: Any, now: datetime, *, early_fetch: EarlyFetch | None = None,
                   since: datetime | None = None) -> dict[str, int]:
    from app.intel.models import CandidateObservation
    from app.intel.sm.models import SmDiscovery
    from app.intel.sm.registry import ensure_wallet
    from app.intel.store import insert_ignore
    from app.models import SecurityAudit, SmartWallet, Token, WalletSource
    from app.smart_money import eligible_holders

    stats = {"tokens": 0, "new_wallets": 0, "discoveries": 0, "skipped_own": 0, "early_fetch_tokens": 0}
    budget = int(settings.intel_sm_discovery_max_per_run)
    per_tok = int(settings.intel_sm_discovery_per_token)
    infra = infra_set(settings.intel_sm_infra_addresses)
    mine = await own_wallets(session)
    since = since or now - timedelta(hours=6)
    rows: list[dict[str, Any]] = []

    async def add(chain: str, addr: str, source: str, token: str | None, cond: bool, detail: dict[str, Any],
                  at: datetime) -> None:
        nonlocal budget
        if addr in mine:
            stats["skipped_own"] += 1
            return
        if addr in infra:
            return
        rows.append({"discovery_key": key(chain, addr, source, token or ""), "chain": chain, "address": addr,
                     "source": source, "token_address": token, "outcome_conditioned": cond, "detail": detail,
                     "observed_at": at})
        if budget <= 0:
            return
        from app.intel.sm.models import SmWallet

        exists = (await session.execute(select(SmWallet.id).where(SmWallet.chain == chain,
                                                                  SmWallet.address == addr))).first()
        if exists is None:
            budget -= 1
            stats["new_wallets"] += 1
        await ensure_wallet(session, chain, addr, source=source, observed_at=at, outcome_conditioned=cond,
                            detail={"token": token, **detail})

    # 1. V1 registry wallets (picked from rallies -> outcome_conditioned)
    for w in (await session.execute(select(SmartWallet))).scalars().all():
        src = getattr(w.source, "value", w.source)
        at = utc(w.created_at) or now
        await add(str(getattr(w.chain, "value", w.chain)), w.address, f"v1_{src}", None, True,
                  {"v1_enabled": bool(w.enabled), "v1_source": src}, min(at, now))

    # 2. holder snapshots of sampled observed candidates (all outcomes, decided before the outcome is known)
    obs = (await session.execute(select(CandidateObservation.chain, CandidateObservation.token_address)
                                 .where(CandidateObservation.observed_at >= since,
                                        CandidateObservation.observed_at <= now)
                                 .limit(50_000))).all()
    toks = select_tokens([(c, a) for c, a in obs], settings.intel_sm_discovery_token_rate,
                         settings.intel_sm_discovery_max_tokens)
    stats["tokens"] = len(toks)
    from app.models import Chain

    for chain, tok in toks:
        row = (await session.execute(select(Token.id).where(Token.address == tok))).first()
        audit = None
        if row is not None:
            audit = (await session.execute(select(SecurityAudit).where(SecurityAudit.token_id == row[0]))
                     ).scalars().first()
        if audit is not None and utc(audit.fetched_at) and utc(audit.fetched_at) <= now:
            try:
                ch = Chain(chain)
            except ValueError:
                continue
            # old Solana audits list token accounts, not owners: unusable as wallets
            if ch != Chain.solana or (audit.raw or {}).get("holders_are_owners"):
                hs = eligible_holders(ch, audit.top_holders or [], settings.smart_auto_max_holder_pct)
                for rank, a in enumerate(hs[:per_tok]):
                    await add(chain, a, "holder_snapshot", tok, False,
                              {"rank": rank, "audit_fetched_at": utc(audit.fetched_at).isoformat()},
                              utc(audit.fetched_at))
        if early_fetch is not None and stats["early_fetch_tokens"] < settings.intel_sm_early_fetch_tokens:
            stats["early_fetch_tokens"] += 1
            try:
                buyers = await early_fetch(chain, tok)
            except Exception:
                buyers = []
            for rank, (a, t) in enumerate(buyers[:per_tok]):
                await add(chain, a, "early_buyer", tok, False, {"rank": rank, "bought_at": t.isoformat()}, now)
    stats["discoveries"] = await insert_ignore(session, SmDiscovery, rows, ["discovery_key"])
    return stats
