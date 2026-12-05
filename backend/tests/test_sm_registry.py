"""Smart Money V2: point-in-time registry, look-ahead prevention, discovery selection bias."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.intel.features import utc
from app.intel.sm.discovery import discover, sampled_token, select_tokens
from app.intel.sm.registry import (ALLOWED, S, Ev, TransitionError, check, decide, ensure_wallet, event_row,
                                   intervals, registry_at, state_at, transition)
from tests.intel_helpers import T0, run_db


def test_lifecycle_has_eight_states_and_enforced_transitions():
    assert set(ALLOWED) == set(S.ALL) and len(S.ALL) == 8
    check(None, S.DISCOVERED)
    with pytest.raises(TransitionError):
        check(None, S.QUALIFIED)              # nobody starts eligible
    with pytest.raises(TransitionError):
        check(S.DISCOVERED, S.TRUSTED)        # no skipping the evidence stages
    with pytest.raises(TransitionError):
        check(S.EXCLUDED, S.OBSERVING)        # excluded is terminal
    check(S.CANDIDATE, S.QUALIFIED)


def test_events_are_never_backdated_before_their_evidence():
    with pytest.raises(TransitionError):
        event_row("solana", "W", S.CANDIDATE, S.QUALIFIED, T0, source="evaluation", reason="x",
                  evidence_until=T0 + timedelta(minutes=1))
    row = event_row("solana", "W", S.CANDIDATE, S.QUALIFIED, T0 + timedelta(minutes=1), source="evaluation",
                    reason="x", evidence_until=T0)
    assert row["effective_at"] >= row["evidence_until"]


def test_state_at_and_membership_intervals_keep_history():
    evs = [Ev(S.DISCOVERED, T0), Ev(S.OBSERVING, T0 + timedelta(days=1)), Ev(S.CANDIDATE, T0 + timedelta(days=3)),
           Ev(S.QUALIFIED, T0 + timedelta(days=10)), Ev(S.DEGRADED, T0 + timedelta(days=20)),
           Ev(S.QUALIFIED, T0 + timedelta(days=25)), Ev(S.EXCLUDED, T0 + timedelta(days=30))]
    assert state_at(evs, T0 - timedelta(seconds=1)) is None
    assert state_at(evs, T0 + timedelta(days=9)) == S.CANDIDATE          # not yet eligible on day 9
    assert state_at(evs, T0 + timedelta(days=10)) == S.QUALIFIED
    assert state_at(evs, T0 + timedelta(days=40)) == S.EXCLUDED          # removed, history kept
    assert intervals(evs) == [(T0 + timedelta(days=10), T0 + timedelta(days=20)),
                              (T0 + timedelta(days=25), T0 + timedelta(days=30))]


def test_registry_at_never_uses_a_later_promotion():
    async def body(sf):
        async with sf() as s:
            w = await ensure_wallet(s, "solana", "WalletA", source="holder_snapshot", observed_at=T0)
            await transition(s, w, S.OBSERVING, T0 + timedelta(hours=1), source="evaluation", reason="trade")
            await transition(s, w, S.CANDIDATE, T0 + timedelta(days=2), source="evaluation", reason="10 trades")
            await transition(s, w, S.QUALIFIED, T0 + timedelta(days=5), source="evaluation", reason="score")
            await s.commit()
            before = await registry_at(s, "solana", T0 + timedelta(days=4))
            after = await registry_at(s, "solana", T0 + timedelta(days=5))
            assert utc(w.first_eligible_at) == T0 + timedelta(days=5) and utc(w.first_observed_at) == T0
            return before, after
    before, after = run_db(body)
    assert before == set() and after == {"WalletA"}


def test_concurrent_discovery_of_one_wallet_keeps_one_row_and_one_event():
    async def body(sf):
        from app.intel.sm.models import SmRegistryEvent, SmWallet

        async def one(i):
            async with sf() as s:
                await ensure_wallet(s, "solana", "Same", source=f"src{i}", observed_at=T0)
                await s.commit()
        for i in range(3):
            await one(i)
        async with sf() as s:
            w = (await s.execute(select(func.count()).select_from(SmWallet))).scalar()
            e = (await s.execute(select(func.count()).select_from(SmRegistryEvent))).scalar()
            first = (await s.execute(select(SmWallet.first_source))).scalar()
        return w, e, first
    assert run_db(body) == (1, 1, "src0")


def _m(n, toks, last=T0, **kw):
    return {"closed_trades": n, "independent_tokens": toks, "last_trade_at": last.isoformat(), **kw}


def test_decide_promotes_only_on_evidence_and_excludes_bots():
    now = T0 + timedelta(days=1)
    assert decide(S.DISCOVERED, _m(1, 1), {}, [], now).to_state == S.OBSERVING
    assert decide(S.OBSERVING, _m(9, 9), {}, [], now) is None
    assert decide(S.OBSERVING, _m(12, 6), {}, [], now).to_state == S.CANDIDATE
    good = {"score": 70.0, "confidence": 0.4}
    assert decide(S.CANDIDATE, _m(12, 6, expectancy_ci=(-1.0, 9.0)), good, [], now) is None   # CI crosses 0
    assert decide(S.CANDIDATE, _m(12, 6, expectancy_ci=(1.0, 9.0)), good, [], now).to_state == S.QUALIFIED
    assert decide(S.QUALIFIED, _m(12, 6), {"score": 45.0, "confidence": .4}, [], now).to_state == S.DEGRADED
    bot = [{"label": "mev_sandwich", "confidence": "high"}]
    assert decide(S.QUALIFIED, _m(50, 30), good, bot, now).to_state == S.EXCLUDED
    idle = _m(30, 10, last=T0 - timedelta(days=60))
    assert decide(S.QUALIFIED, idle, good, [], now).to_state == S.SUSPENDED


def test_discovery_sample_is_outcome_blind():
    toks = [("solana", f"Tok{i:040d}") for i in range(2000)]
    winners = {t for i, t in enumerate(toks) if i % 7 == 0}          # outcomes the sampler must not see
    a = select_tokens(toks, 0.1, 10_000)
    b = select_tokens(list(reversed(toks)), 0.1, 10_000)
    assert a == b and 120 <= len(a) <= 280                           # same picks whatever the order, ~10 %
    share = sum(1 for t in a if t in winners) / len(a)
    assert abs(share - 1 / 7) < 0.07                                  # winners not over-represented
    assert sampled_token("X", 1.0)


def test_discover_includes_losers_excludes_own_wallets_and_marks_v1_wallets():
    async def body(sf):
        from app.intel.models import CandidateObservation
        from app.intel.sm.models import SmDiscovery, SmWallet
        from app.models import Chain, SecurityAudit, SmartWallet, Token, TradingAccount, WalletSource

        async with sf() as s:
            s.add(TradingAccount(name="main", pubkey="OwnWa11et11111111111111111111111111111111", size_usd=10.0,
                                 max_open_usd=100.0, max_daily_loss_usd=50.0))
            s.add(SmartWallet(chain=Chain.solana, address="V1Wa11et11111111111111111111111111111111",
                              source=WalletSource.auto, created_at=T0 - timedelta(days=3)))
            for i, won in ((1, True), (2, False)):
                tok = Token(chain=Chain.solana, address=f"Mint{i}" + "1" * 38, symbol=f"T{i}")
                s.add(tok)
                await s.flush()
                s.add(SecurityAudit(token_id=tok.id, raw={"holders_are_owners": True}, fetched_at=T0, top_holders=[
                    {"address": f"Holder{i}" + "1" * 36, "pct": 2.0},
                    {"address": "OwnWa11et11111111111111111111111111111111", "pct": 1.0},
                    {"address": "11111111111111111111111111111111", "pct": 1.0}]))
                s.add(CandidateObservation(observation_key=f"k{i}", cycle_id="c", chain="solana",
                                           token_address=tok.address, stage="filtered", observed_at=T0))
            await s.commit()
        settings = SimpleNamespace(intel_sm_discovery_max_per_run=50, intel_sm_discovery_per_token=5,
                                   intel_sm_infra_addresses=[], intel_sm_discovery_token_rate=1.0,
                                   intel_sm_discovery_max_tokens=10, intel_sm_early_fetch_tokens=0,
                                   smart_auto_max_holder_pct=5.0)
        async with sf() as s:
            st = await discover(s, settings, T0 + timedelta(minutes=5))
            await s.commit()
            ws = {w.address: w for w in (await s.execute(select(SmWallet))).scalars()}
            disc = (await s.execute(select(SmDiscovery))).scalars().all()
        return st, ws, disc
    st, ws, disc = run_db(body)
    assert "OwnWa11et11111111111111111111111111111111" not in ws and st["skipped_own"] >= 1
    assert "11111111111111111111111111111111" not in ws                  # infrastructure
    assert {"Holder1" + "1" * 36, "Holder2" + "1" * 36} <= set(ws)        # the later loser's holders too
    v1 = ws["V1Wa11et11111111111111111111111111111111"]
    assert v1.outcome_conditioned and v1.first_source == "v1_auto" and v1.state == S.DISCOVERED
    assert not ws["Holder1" + "1" * 36].outcome_conditioned
    assert all(d.observed_at is not None for d in disc)
