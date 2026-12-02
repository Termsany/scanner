"""Phase 5 and 6: early discovery events, ticks, latency, momentum, lifecycle, first buyers, manipulation indicators,
deployer reputation, risk, shadow decisions and the engine. Everything here is research only."""

from __future__ import annotations

import asyncio
import base64
import struct
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from sqlalchemy import func, select

from app import discovery_tap
from app.config import get_settings
from app.intel.early import deployer as D
from app.intel.early import first_buyers as FB
from app.intel.early import latency as L
from app.intel.early import lifecycle as LC
from app.intel.early import manipulation as MI
from app.intel.early import momentum as MO
from app.intel.early import normalize as N
from app.intel.early import score as SC
from app.intel.early import ticks as TK
from app.intel.early.ingest import Ingestor
from tests.intel_helpers import T0, run_db

MINT = "Mint1111111111111111111111111111111111111111"
DEV = "Dev11111111111111111111111111111111111111111"


def settings(**kw):
    base = {"intel_tick_max_per_minute": 3000, "intel_discovery_drain_max": 5000, "intel_batch_rows": 250,
            "intel_yield_ms": 4.0, "intel_pause_ms": 0.0, "intel_offload": "inline"}
    return get_settings().model_copy(update={**base, **kw})


def item(source, kind, wall, seq=1, **data):
    return {"seq": seq, "source": source, "kind": kind, "wall": wall.timestamp(), "mono": 0.0, "data": data}


def pp(tx_type, wall, *, mint=MINT, trader="W1", sol=0.5, tokens=1_000_000.0, sig=None, **extra):
    msg = {"txType": tx_type, "mint": mint, "traderPublicKey": trader, "solAmount": sol, "tokenAmount": tokens,
           "signature": sig or f"sig-{tx_type}-{trader}-{wall.timestamp()}", **extra}
    return item("pumpportal", tx_type, wall, msg=msg)


def curve_b64(v_tok, v_sol, r_tok, r_sol, supply=1_000_000_000_000_000, complete=False):
    raw = b"\x00" * 8 + struct.pack("<QQQQQ", v_tok, v_sol, r_tok, r_sol, supply) + bytes([1 if complete else 0])
    return base64.b64encode(raw).decode()


def curve_item(wall, r_sol, *, slot=1, r_tok=700_000_000 * 10 ** 6, v_sol=None, v_tok=1_000_000_000 * 10 ** 6):
    v_sol = v_sol if v_sol is not None else 30 * 10 ** 9 + r_sol
    return item("helius_curve", "curve_account", wall, mint=MINT, data=curve_b64(v_tok, v_sol, r_tok, r_sol),
                slot=slot)


# ---- tap --------------------------------------------------------------------------------------------------------
def test_tap_is_a_no_op_until_installed_and_never_raises():
    discovery_tap.TAP = None
    discovery_tap.emit("pumpportal", "create", msg={})          # nothing installed: nothing happens
    discovery_tap.connected("pumpportal")
    t = discovery_tap.install(3)
    try:
        for i in range(5):
            discovery_tap.emit("pumpportal", "buy", msg={"i": i})
        assert len(t.q) == 3 and t.dropped == {"pumpportal": 2} and t.emitted == {"pumpportal": 5}
        discovery_tap.disconnected("pumpportal", "boom")
        discovery_tap.connected("pumpportal")
        items, marks = t.drain(10)
        assert [x["data"]["msg"]["i"] for x in items] == [2, 3, 4]   # oldest dropped, order kept
        assert [m["state"] for m in marks] == ["disconnected", "connected"]
        t.put = None                                              # a broken tap must not break the feed
        discovery_tap.emit("pumpportal", "buy", msg={})
    finally:
        discovery_tap.TAP = None


def test_v1_feeds_do_not_import_research_code():
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1] / "app"
    tap_src = (root / "discovery_tap.py").read_text(encoding="utf-8")
    assert "from app" not in tap_src and "import app" not in tap_src
    for f in ("curve.py", "grad.py", "live.py", "paper.py", "scoring_engine.py", "curve_live.py"):
        src = (root / f).read_text(encoding="utf-8")
        assert "app.intel" not in src, f


# ---- normalization, duplicates, order, finality, gaps -----------------------------------------------------------
def test_duplicates_are_stored_once_and_out_of_order_items_keep_their_times():
    async def body(sf):
        from app.intel.early.models import EdEvent, EdTick

        ing = Ingestor(settings(), clock=lambda: T0 + timedelta(minutes=5))
        later = pp("buy", T0 + timedelta(seconds=20), trader="W2", sig="s2")
        earlier = pp("create", T0, trader=DEV, sig="s0", initialBuy=10_000_000)
        batch = [later, earlier, later]                        # out of order, with a duplicate
        async with sf() as s:
            evs, tks = ing.normalize(batch)
            await ing.write(s, evs, tks)
            evs, tks = ing.normalize([later])
            ing.recent = type(ing.recent)()                    # a restart forgets the in-memory key set
            await ing.write(s, evs, tks)
            await s.commit()
            n_swaps = (await s.execute(select(func.count()).select_from(EdEvent).where(EdEvent.kind == "SWAP"))).scalar()
            n_ticks = (await s.execute(select(func.count()).select_from(EdTick))).scalar()
            created = (await s.execute(select(EdEvent.detected_at).where(EdEvent.kind == "TOKEN_CREATED"))).scalar()
            first = (await s.execute(select(EdEvent).where(EdEvent.kind == "FIRST_TRADE"))).scalars().all()
        return n_swaps, n_ticks, created, first
    n_swaps, n_ticks, created, first = run_db(body)
    assert n_swaps == 1 and n_ticks == 1
    assert created.replace(tzinfo=timezone.utc) == T0
    assert len(first) == 1                                     # FIRST_TRADE dedupes per token and provider


def test_confirmed_source_upgrades_provisional_events_of_the_same_transaction():
    async def body(sf):
        from app.intel.early.models import EdEvent

        ing = Ingestor(settings(), clock=lambda: T0 + timedelta(minutes=1))
        mig = item("pumpportal_migration", "migrate", T0, msg={"txType": "migrate", "mint": MINT, "signature": "M1"})
        conf = item("helius_migration_tx", "migration_tx", T0 + timedelta(seconds=2), mint=MINT, signature="M1",
                    slot=99, block_time=int((T0 - timedelta(seconds=1)).timestamp()),
                    pool={"pool": "Pool1", "base_mint": MINT})
        async with sf() as s:
            await ing.write(s, *ing.normalize([mig]))
            await s.commit()
            before = (await s.execute(select(EdEvent.commitment).where(EdEvent.provider == "pumpportal_migration"))).scalar()
            await ing.write(s, *ing.normalize([conf]))
            await s.commit()
            after = (await s.execute(select(EdEvent.commitment).where(EdEvent.provider == "pumpportal_migration"))).scalar()
            chain_ev = (await s.execute(select(EdEvent).where(EdEvent.provider == "helius_migration_tx",
                                                              EdEvent.kind == "TOKEN_GRADUATED"))).scalar_one()
            pool = (await s.execute(select(func.count()).select_from(EdEvent).where(EdEvent.kind == "POOL_CREATED"))).scalar()
        return before, after, chain_ev, pool
    before, after, chain_ev, pool = run_db(body)
    assert before == "provider" and after == "confirmed"
    assert chain_ev.time_source == "chain" and chain_ev.slot == 99 and pool == 1


def test_reconnects_restarts_overflow_and_tick_budget_become_gap_rows():
    async def body(sf):
        from app.intel.early.models import EdStreamGap
        from app.intel.store import checkpoint

        tap = discovery_tap.Tap(2)
        clock = [T0]
        ing = Ingestor(settings(intel_tick_max_per_minute=1), tap=tap, clock=lambda: clock[0])
        async with sf() as s:
            cp = await checkpoint(s, "early:ingest")
            cp.state = {"last_drain_at": (T0 - timedelta(minutes=10)).isoformat()}
            await s.commit()
            for i in range(4):
                tap.put("pumpportal", "buy", pp("buy", T0 + timedelta(seconds=i), trader=f"W{i}")["data"])
            tap.streams.append({"source": "helius_curve", "state": "disconnected",
                                "wall": (T0 + timedelta(seconds=10)).timestamp(), "detail": "eof"})
            await ing.drain(s)
            await s.commit()
            tap.streams.append({"source": "helius_curve", "state": "connected",
                                "wall": (T0 + timedelta(seconds=30)).timestamp(), "detail": None})
            clock[0] = T0 + timedelta(seconds=40)
            await ing.drain(s)
            await s.commit()
            gaps = (await s.execute(select(EdStreamGap))).scalars().all()
        return gaps
    gaps = run_db(body)
    reasons = sorted({g.reason for g in gaps})
    assert reasons == ["disconnected", "restart", "tap_overflow", "tick_budget"]
    disc = next(g for g in gaps if g.reason == "disconnected")
    assert disc.ended_at is not None                           # the reconnect closed it
    assert next(g for g in gaps if g.reason == "tap_overflow").detail["dropped_items"] == 2


# ---- ticks ------------------------------------------------------------------------------------------------------
def test_curve_state_is_parsed_exactly_and_missing_sol_price_stays_null():
    st = N.parse_curve_raw(curve_b64(1_000_000_000_000_000, 30_000_000_001, 700_000_000_000_000, 1))
    assert st["v_sol"] == 30_000_000_001 and isinstance(st["v_sol"], int)
    assert st["price_native"] == Decimal("30.000000001") / Decimal("1000000000")
    _e, tks = N.from_curve_account(curve_item(T0, 5 * 10 ** 9), {})
    row = tks[0].row(None)
    assert row["price_usd"] is None and row["usd_source"] is None and "usd_unavailable" in row["flags"]
    row2 = tks[0].row(Decimal("150"))
    assert row2["price_usd"] == tks[0].price_native * Decimal("150")
    assert row2["liquidity_native_raw"] == Decimal(5 * 10 ** 9)


def test_stale_and_abnormal_ticks_are_flagged_not_used():
    ts = [MO.T(T0 + timedelta(seconds=i), "curve_state", "helius_curve", Decimal("0.00001"), liq_raw=i)
          for i in range(8)]
    ts.append(MO.T(T0 + timedelta(seconds=9), "curve_state", "helius_curve", Decimal("0.01")))   # 1000x
    ts.append(MO.T(T0 + timedelta(seconds=10), "curve_state", "helius_curve", Decimal("0.00001")))
    slots = list(range(100, 109)) + [50]                                                          # last is late
    fl = TK.quality_flags(ts, slots)
    assert "abnormal_price" in fl[8] and "stale" in fl[9]
    assert len(TK.clean(ts, slots)) == 8


def test_bars_keep_ohlc_and_flow():
    rows = [("solana", MINT, T0 + timedelta(seconds=s), "pumpportal", Decimal(p), side, w, q)
            for s, p, side, w, q in [(1, "2", 1, "a", 10), (20, "5", 1, "b", 20), (40, "1", -1, "a", 7),
                                     (59, "3", 1, "c", 1)]]
    (b,) = TK.bars(rows)
    assert (b["open_native"], b["high_native"], b["low_native"], b["close_native"]) == (2, 5, 1, 3)
    assert b["buy_quote_raw"] == 31 and b["sell_quote_raw"] == 7 and b["unique_wallets"] == 3


def test_tick_retention_downsamples_before_deleting():
    async def body(sf):
        from app.intel.early.models import EdTick, EdTickBar

        s_ = settings(intel_tick_retention_hours=1, intel_tick_bar_retention_days=30)
        old = [N.Tk("solana", MINT, "swap", T0 + timedelta(seconds=i * 10), "receipt", "pumpportal",
                    Decimal("0.0001"), side=1, wallet=f"w{i}", quote_raw=10, tx=f"t{i}") for i in range(12)]
        from app.intel.store import insert_ignore

        async with sf() as s:
            await insert_ignore(s, EdTick, [t.row(None) for t in old], ["tick_key"])
            await s.commit()
            r = await TK.downsample_and_expire(s, s_, T0 + timedelta(hours=3))
            await s.commit()
            left = (await s.execute(select(func.count()).select_from(EdTick))).scalar()
            bars = (await s.execute(select(EdTickBar))).scalars().all()
        return r, left, bars
    r, left, bars = run_db(body)
    assert left == 0 and r["ticks_expired"] == 12
    assert len(bars) == 2 and sum(b.n_ticks for b in bars) == 12


def test_stream_ticks_make_short_copy_delays_measurable():
    async def body(sf):
        from app.intel.early.models import EdTick
        from app.intel.sm.copyability import CopyCosts, CopyEntry, copy_return
        from app.intel.sm.engine import ticks_for
        from app.intel.store import insert_ignore

        tks = [N.Tk("solana", MINT, "swap", T0 + timedelta(seconds=i), "receipt", "pumpportal",
                    Decimal("0.0000001") * (100 + i), side=1, wallet="w", quote_raw=10 ** 9, tx=f"t{i}")
               for i in range(0, 120)]
        async with sf() as s:
            await insert_ignore(s, EdTick, [t.row(Decimal("150")) for t in tks], ["tick_key"])
            await s.commit()
            ticks = (await ticks_for(s, "solana", [MINT], T0 - timedelta(minutes=1), T0 + timedelta(hours=1)))[MINT]
        e = CopyEntry(T0, T0 + timedelta(seconds=60), 10.0, 100.0, MINT)
        return [copy_return(e, ticks, d, CopyCosts(min_liquidity_usd=0))[0] for d in (1, 5, 10, 20)]
    assert run_db(body) == ["ok", "ok", "ok", "ok"]


# ---- latency ----------------------------------------------------------------------------------------------------
def test_latency_compares_sources_on_the_same_tokens_and_never_guesses_block_time():
    rows = []
    for i in range(10):
        t = T0 + timedelta(minutes=i)
        tok = f"tok{i}"
        rows.append(("TOKEN_CREATED", tok, "pumpportal", None, "receipt", t, t + timedelta(milliseconds=200)))
        rows.append(("POOL_CREATED", tok, "dexscreener", t - timedelta(seconds=1), "provider",
                     t + timedelta(seconds=60 + i), t + timedelta(seconds=61 + i)))
    r = L.compute(rows)
    lag = r["same_token_lag_s"]
    assert lag["pumpportal:TOKEN_CREATED"]["p50"] == 0 and lag["pumpportal:TOKEN_CREATED"]["first_share"] == 1
    assert lag["dexscreener:TOKEN_CREATED"]["p50"] == 64 and lag["dexscreener:TOKEN_CREATED"]["p99"] == 69
    assert r["source_delay_not_measurable"]["pumpportal:TOKEN_CREATED"] == 10
    assert "pumpportal:TOKEN_CREATED" not in r["source_delay_s"]
    assert r["source_delay_s"]["dexscreener:POOL_CREATED"]["n"] == 10
    assert r["internal_delay_s"]["pumpportal"]["p50"] == 0.2
    assert L.summary([1.0, 2.0])["p50"] is None                 # too few values: no percentile


# ---- momentum ---------------------------------------------------------------------------------------------------
def _swaps(n, *, start=T0, step=1.0, wallet=lambda i: f"w{i}", side=lambda i: 1, q=10 ** 8, price=None):
    return [MO.T(start + timedelta(seconds=i * step), "swap", "pumpportal",
                 price(i) if price else Decimal("0.0000001") * (100 + i), side(i), wallet(i), q, token_raw=10 ** 12)
            for i in range(n)]


def test_momentum_respects_source_resolution_and_gaps():
    as_of = T0 + timedelta(seconds=60)
    dex = [MO.T(T0 + timedelta(seconds=30 * i), "swap", "dexscreener", Decimal("1")) for i in range(3)]
    m = MO.momentum(dex, as_of)["windows"]
    assert m["5"]["price"]["available"] is False and m["5"]["trade_rate"]["available"] is False
    assert m["5"]["holders"]["available"] is False
    m2 = MO.momentum(_swaps(60), as_of)["windows"]
    assert m2["5"]["trade_rate"]["available"] and m2["5"]["trade_rate"]["n"] == 4      # (55 s, 60 s]
    assert m2["60"]["buyers"]["unique_buyers"] == 59          # (0 s, 60 s]
    assert m2["5"]["price"]["return_pct"] > 0
    gapped = MO.momentum(_swaps(60), as_of, gaps=[(T0 + timedelta(seconds=40), T0 + timedelta(seconds=41))])["windows"]
    assert gapped["5"]["trade_rate"]["available"] is True             # window and its baseline: 50-60 s
    assert gapped["15"]["available"] is False and gapped["15"]["reason"] == "coverage gap in window"


# ---- lifecycle --------------------------------------------------------------------------------------------------
def test_lifecycle_uses_only_present_evidence():
    st, ev, conf = LC.classify(LC.LcInput(as_of=T0))
    assert st == "UNKNOWN" and conf == "low"
    st, *_ = LC.classify(LC.LcInput(as_of=T0, created_at=T0))
    assert st == "CREATED"
    st, *_ = LC.classify(LC.LcInput(as_of=T0 + timedelta(hours=2), created_at=T0, first_trade_at=T0,
                                    last_activity_at=T0 + timedelta(minutes=10)))
    assert st == "INACTIVE"
    st, ev, _ = LC.classify(LC.LcInput(as_of=T0 + timedelta(minutes=5), created_at=T0, first_trade_at=T0,
                                       last_activity_at=T0 + timedelta(minutes=5), progress=85.0))
    assert st == "GRADUATING" and ev["progress"] == 85.0
    st, *_ = LC.classify(LC.LcInput(as_of=T0 + timedelta(minutes=5), created_at=T0, first_trade_at=T0,
                                    last_activity_at=T0 + timedelta(minutes=5), graduated_at=T0 + timedelta(minutes=4)))
    assert st == "GRADUATED"
    st, *_ = LC.classify(LC.LcInput(as_of=T0 + timedelta(minutes=5), created_at=T0, first_trade_at=T0,
                                    last_activity_at=T0 + timedelta(minutes=5),
                                    liquidity_removed={"drop_pct": 90}))
    assert st == "LIQUIDITY_DETERIORATION"
    x = LC.LcInput(as_of=T0, created_at=T0)
    assert LC.transition("solana", MINT, "CREATED", x, T0) is None          # no change, no event
    assert LC.transition("solana", MINT, None, x, T0)["to_state"] == "CREATED"
    assert set(LC.STATES) >= {"EARLY_ACCUMULATION", "EXPANSION", "DISTRIBUTION"} and len(LC.STATES) == 12


# ---- first buyers -----------------------------------------------------------------------------------------------
def test_first_buyers_are_judged_with_wallet_state_at_launch():
    async def body(sf):
        from app.intel.early.engine import _wallet_views
        from app.intel.sm.models import SmRegistryEvent
        from app.intel.sm.registry import event_row
        from app.intel.store import insert_ignore

        rows = [event_row("solana", "early_smart", None, "DISCOVERED", T0 - timedelta(days=9), source="t", reason="t"),
                event_row("solana", "early_smart", "DISCOVERED", "OBSERVING", T0 - timedelta(days=8), source="t", reason="t"),
                event_row("solana", "early_smart", "OBSERVING", "CANDIDATE", T0 - timedelta(days=7), source="t", reason="t"),
                event_row("solana", "early_smart", "CANDIDATE", "QUALIFIED", T0 - timedelta(days=6), source="t", reason="t"),
                event_row("solana", "late_smart", None, "DISCOVERED", T0 - timedelta(days=9), source="t", reason="t"),
                event_row("solana", "late_smart", "DISCOVERED", "OBSERVING", T0 - timedelta(days=8), source="t", reason="t"),
                event_row("solana", "late_smart", "OBSERVING", "CANDIDATE", T0 - timedelta(days=7), source="t", reason="t"),
                event_row("solana", "late_smart", "CANDIDATE", "QUALIFIED", T0 + timedelta(hours=1), source="t", reason="t")]
        async with sf() as s:
            await insert_ignore(s, SmRegistryEvent, rows, ["event_key"])
            await s.commit()
            views, _ = await _wallet_views(s, "solana", ["early_smart", "late_smart", "nobody"], T0)
        return views
    views = run_db(body)
    assert views["early_smart"].state == "QUALIFIED" and views["late_smart"].state == "CANDIDATE"
    ticks = _swaps(3, start=T0 + timedelta(seconds=2), wallet=lambda i: ["early_smart", "late_smart", "nobody"][i])
    r = FB.analyze(ticks, T0, T0 + timedelta(hours=2), views=lambda w: views.get(w, FB.View(None)))
    assert r["smart_money"]["eligible_wallets"] == 1 and r["smart_money"]["wallets"] == ["early_smart"]
    assert FB.analyze([], T0, T0)["available"] is False


def test_first_buyers_count_cluster_entities_developer_links_and_early_sells():
    ticks = _swaps(4, start=T0 + timedelta(seconds=1), wallet=lambda i: ["a", "b", "c", "d"][i])
    ticks.append(MO.T(T0 + timedelta(seconds=30), "swap", "pumpportal", Decimal("0.00001"), -1, "a", 5 * 10 ** 7))
    r = FB.analyze(ticks, T0, T0 + timedelta(minutes=2), member_of={"a": "C1", "b": "C1"},
                   funded_by={"c": {DEV}, "d": {"F"}}, deployer=DEV)
    assert r["independent"]["entities"] == 3 and r["independent"]["wallets"] == 4
    assert r["developer"]["linked_buyers"] == 1
    assert r["early_selling"]["sellers"] == 1 and r["early_selling"]["sell_to_buy"] == 0.125


# ---- manipulation -----------------------------------------------------------------------------------------------
def _rt(wallet_buy, wallet_sell, n, q=10 ** 9, start=T0):
    out = []
    for i in range(n):
        out.append(MO.T(start + timedelta(seconds=4 * i), "swap", "pumpportal", Decimal("0.0001"), 1, wallet_buy, q))
        out.append(MO.T(start + timedelta(seconds=4 * i + 2), "swap", "pumpportal", Decimal("0.0001"), -1,
                        wallet_sell, q))
    return out


def test_wash_trading_inside_a_cluster_is_flagged_and_organic_volume_is_lower():
    organic = _swaps(10, start=T0, wallet=lambda i: f"org{i}", q=10 ** 9)
    wash = _rt("x1", "x2", 6, start=T0 + timedelta(seconds=1))
    inds, v = MI.wash(organic + wash, member_of={"x1": "CX", "x2": "CX"})
    kinds = {i.kind for i in inds}
    assert "circular_trading" in kinds
    assert all(i.status == "inferred" for i in inds)
    assert v["gross_lamports"] == 22 * 10 ** 9 and v["organic_estimate_lamports"] == 10 * 10 ** 9
    lo, hi = v["organic_range_lamports"]
    assert lo <= v["organic_estimate_lamports"] <= hi


def test_arbitrage_and_frequency_alone_are_not_wash_trading():
    arb = _rt("arb", "arb", 8)
    inds, v = MI.wash(arb, classes={"arb": {"arbitrage_bot"}})
    assert inds == [] and v["market_making_lamports"] == 16 * 10 ** 9
    busy = _swaps(30, wallet=lambda i: "busy", side=lambda i: 1 if i % 3 else -1, q=10 ** 9)
    inds, _ = MI.wash(busy + _swaps(30, wallet=lambda i: f"o{i}"))
    assert not [i for i in inds if i.kind in ("wash_trading", "self_trading", "circular_trading")]


def test_bundle_needs_funding_links_and_timing_alone_is_low():
    early = _swaps(5, start=T0 + timedelta(seconds=1), step=0.0, wallet=lambda i: f"b{i}")
    inds, ev = MI.bundle(early, T0)
    assert len(inds) == 1 and inds[0].severity == "low" and inds[0].status == "inferred"
    inds, _ = MI.bundle(early, T0, deployer=DEV, funded_by={"b0": {DEV}, "b1": {DEV}, "b2": {DEV}})
    assert inds[0].status == "observed" and inds[0].severity == "medium"
    assert MI.bundle([], T0)[1]["available"] is False


def test_concentration_is_cluster_adjusted():
    ticks = [MO.T(T0 + timedelta(seconds=i + 1), "swap", "pumpportal", Decimal("0.0001"), 1, w, 10 ** 9,
                  token_raw=60_000_000 * 10 ** 6) for i, w in enumerate(["a", "b", "c"])]
    _i, plain = MI.concentration(ticks, T0, T0 + timedelta(minutes=1))
    inds, adj = MI.concentration(ticks, T0, T0 + timedelta(minutes=1), member_of={"a": "C", "b": "C"})
    assert plain["top_entity_share"] == 0.06 and adj["top_entity_share"] == 0.12
    assert any(i.kind == "holder_concentration" for i in inds)
    assert adj["early_supply_share_at_30s"] == 0.18


def test_graduation_migration_is_not_a_liquidity_removal():
    grad = T0 + timedelta(minutes=30)
    near = [{"kind": "LIQUIDITY_REMOVED", "at": grad + timedelta(minutes=2), "data": {"drop_pct": 95}}]
    inds, r = MI.liquidity(near, [], graduated_at=grad)
    assert inds == [] and r["migrations"] == 1
    far = [{"kind": "LIQUIDITY_REMOVED", "at": grad + timedelta(hours=3), "data": {"drop_pct": 95}}]
    inds, r = MI.liquidity(far, [], graduated_at=grad)
    assert inds[0].kind == "rapid_liquidity_removal" and inds[0].severity == "high" and inds[0].status == "inferred"


# ---- deployer ---------------------------------------------------------------------------------------------------
def test_deployer_history_never_uses_outcomes_learned_later():
    t = T0
    hist = [D.Launch("old1", t - timedelta(days=3), "rugged", t - timedelta(days=2)),
            D.Launch("old2", t - timedelta(days=2), "rugged", t + timedelta(hours=1)),    # known only later
            D.Launch("future", t + timedelta(days=1), "graduated", t + timedelta(days=2))]
    r = D.reputation(hist, t)
    assert r["evidence"]["launches_before"] == 2 and r["evidence"]["known_outcomes"] == 1
    assert r["evidence"]["outcomes"] == {"graduated": 0, "died": 0, "rugged": 1}


def test_new_deployer_is_not_penalised_for_no_history():
    r = D.reputation([], T0)
    assert r["reputation"] is None and r["confidence"] == 0.0 and r["reasons"] == ["no_history"]
    assert r["risk"] == D.PRIOR_BAD * 100
    good = [D.Launch(f"g{i}", T0 - timedelta(days=i + 2), "graduated", T0 - timedelta(days=i + 1)) for i in range(10)]
    bad = [D.Launch(f"r{i}", T0 - timedelta(days=i + 2), "rugged", T0 - timedelta(days=i + 1)) for i in range(10)]
    rg, rb = D.reputation(good, T0), D.reputation(bad, T0)
    assert rg["reputation"] > 90 and rb["risk"] > rg["risk"] and "rug_history" in rb["reasons"]
    one = D.reputation(bad[:1], T0)                         # small sample stays near the prior
    assert one["confidence"] < 0.2 and one["risk"] < rb["risk"]


def test_outcomes_are_stamped_when_sirb_learns_them():
    x = D.Launch("t", T0)
    assert D.label_outcome(x, T0 + timedelta(hours=1)) is None
    out, known = D.label_outcome(x, T0 + timedelta(hours=30))
    assert out == "died" and known == T0 + timedelta(hours=30)
    y = D.Launch("t", T0, dev_sold_at=T0 + timedelta(minutes=10))
    assert D.label_outcome(y, T0 + timedelta(days=2))[0] == "rugged"


# ---- scores -----------------------------------------------------------------------------------------------------
def test_scores_treat_missing_data_as_unknown_not_safe():
    es = SC.early_score(as_of=T0, first_seen=None, momentum={}, first_buyers={"available": False},
                        lifecycle=None, liquidity_lamports=None)
    assert es["score"] is None and es["data_confidence"] == 0
    rk = SC.risk_score([], deployer=None, summary={})
    assert rk["confidence"] == 0 and rk["score"] >= 50 and rk["data_uncertainty"] == 100
    d, reasons = SC.decide(es, rk, [], min_score=65, max_risk=60)
    assert d == "rejected" and "early_score_unavailable" in reasons and "risk_unknown" in reasons


def test_observed_high_severity_blocks_a_signal():
    mom = MO.momentum(_swaps(120, step=0.5) + [
        MO.T(T0 + timedelta(seconds=i), "curve_state", "helius_curve", Decimal("0.0000001") * (100 + i),
             liq_raw=(10 + i) * 10 ** 9) for i in range(60)], T0 + timedelta(seconds=60))
    fb = FB.analyze(_swaps(20), T0, T0 + timedelta(seconds=60))
    es = SC.early_score(as_of=T0 + timedelta(seconds=60), first_seen=T0, momentum=mom, first_buyers=fb,
                        lifecycle="EARLY_ACCUMULATION", liquidity_lamports=60 * 10 ** 9)
    assert es["score"] is not None and set(es["components"]) == set(SC.WEIGHTS)
    summ = {"volume": {"available": True}, "bundle": {"available": True}, "concentration": {"available": True},
            "liquidity": {}}
    clean = SC.risk_score([], deployer=D.reputation([], T0), summary=summ)
    d, r = SC.decide(es, clean, [], min_score=0, max_risk=60)
    assert d == "signal", r
    bad = [{"kind": "bundled_launch", "status": "observed", "severity": "high", "confidence": 0.85}]
    rk = SC.risk_score(bad, deployer=None, summary=summ)
    d, r = SC.decide(es, rk, bad, min_score=0, max_risk=99)
    assert d == "rejected" and "blocked:bundled_launch" in r


# ---- engine, budgets --------------------------------------------------------------------------------------------
async def engine_pass(sf):
    """One engine pass over a synthetic launch (shared with the PostgreSQL test)."""
    if True:
        from app.intel.early.engine import EarlyEngine
        from app.intel.early.models import EdLaunch, EdLifecycleEvent, EdTick, EdTokenScore
        from app.intel.models import SignalEvent
        from app.intel.sm.sync import record_sol_price
        from app.models import Signal

        tap = discovery_tap.Tap(10_000)
        now = T0 + timedelta(seconds=90)
        tap.q.append(pp("create", T0, trader=DEV, sig="c0", initialBuy=10_000_000))
        for i in range(60):
            w = T0 + timedelta(seconds=1 + i)
            tap.q.append(pp("buy", w, trader=f"b{i}", sig=f"s{i}"))
            tap.q.append(curve_item(w, (1 + i) * 10 ** 9, slot=100 + i))
        eng = EarlyEngine(settings(intel_early_signal_min_score=0.0), sf, tap, clock=lambda: now)
        async with sf() as s:
            await record_sol_price(s, 150.0, T0)
            await s.commit()
        out = await eng.run_once(now)
        async with sf() as s:
            scores = (await s.execute(select(EdTokenScore))).scalars().all()
            lc = (await s.execute(select(EdLifecycleEvent))).scalars().all()
            ticks = (await s.execute(select(func.count()).select_from(EdTick))).scalar()
            launch = (await s.execute(select(EdLaunch))).scalar_one()
            sigs = (await s.execute(select(SignalEvent))).scalars().all()
            v1 = (await s.execute(select(func.count()).select_from(Signal))).scalar()
        return out, scores, lc, ticks, launch, sigs, v1


def check_engine_pass(res):
    out, scores, lc, ticks, launch, sigs, v1 = res
    assert not [k for k, v in out.items() if isinstance(v, dict) and "error" in v], out
    assert out["evaluate"]["scores"] == 1 and out["ingest"]["items"] == 121
    assert ticks == 120 and launch.deployer == DEV and launch.outcome == "open"
    assert len(scores) == 1 and scores[0].decision in ("signal", "rejected") and scores[0].reasons is not None
    assert scores[0].first_buyers["available"] is True
    assert lc and lc[0].to_state in LC.STATES
    assert v1 == 0                                            # never a production signal
    assert all(s.mode == "shadow" and s.strategy_id == "shadow:early_discovery_shadow" for s in sigs)


def test_engine_pass_writes_shadow_rows_only():
    check_engine_pass(run_db(engine_pass))


def test_block_time_lookups_respect_the_budget_and_breaker():
    async def body(sf):
        from app.intel.early.engine import EarlyEngine
        from app.intel.early.models import EdEvent
        from app.intel.store import insert_ignore

        calls = []

        async def rpc(method, params):
            calls.append(params[0])
            return {"blockTime": int(T0.timestamp()) - 1, "slot": 5}
        eng = EarlyEngine(settings(intel_discovery_rpc_sample_rate=1.0, intel_discovery_rpc_per_minute=2), sf,
                          rpc=rpc)
        rows = [N.Ev("TOKEN_CREATED", "solana", f"m{i}", "pumpportal", T0, tx=f"sig{i}").row(T0) for i in range(5)]
        async with sf() as s:
            await insert_ignore(s, EdEvent, rows, ["event_key"])
            await s.commit()
            r = await eng.enrich(s, T0 + timedelta(minutes=1))
            await s.commit()
            n_chain = (await s.execute(select(func.count()).select_from(EdEvent).where(EdEvent.time_source == "chain"))).scalar()
        return r, calls, n_chain
    r, calls, n_chain = run_db(body)
    assert len(calls) == 2 and r["looked_up"] == 2 and r["refused_by_budget"] == 1 and n_chain == 2


def test_flags_default_off():
    s = get_settings()
    assert s.intel_discovery_enabled is False and s.intel_early_enabled is False


def test_engine_returns_at_once_when_disabled():
    from app.intel.early.engine import EarlyEngine

    eng = EarlyEngine(settings(intel_early_enabled=False), None)
    asyncio.run(asyncio.wait_for(eng.run_forever(), 1))


def test_sol_price_points_are_stored_once():
    """Regression: the conflict target must match uq_intel_px, or every SOL price insert fails (PG and SQLite)."""
    async def body(sf):
        from app.intel.models import PriceObservation
        from app.intel.sm.sync import record_sol_price

        async with sf() as s:
            await record_sol_price(s, 150.0, T0)
            await record_sol_price(s, 151.0, T0)
            await s.commit()
            return (await s.execute(select(func.count()).select_from(PriceObservation))).scalar()
    assert run_db(body) == 1


# ---- validation -------------------------------------------------------------------------------------------------
def _vrow(i, decision, score, ret, *, risk_ok=True):
    return {"id": i, "chain": "solana", "token": f"t{i}", "time": T0 + timedelta(hours=i),
            "outcomes": {"24h": {"status": "COMPLETE", "net_return_pct": ret, "mfe_pct": abs(ret) + 5, "mae_pct": -5,
                                 "sellable": True, "first_hit": {}}},
            "early_score": score, "early": {"components": {k: score for k in SC.WEIGHTS}}, "risk_score": 10,
            "risk": {"summary": {"volume": {"available": True, "gross_lamports": 100 + i,
                                            "organic_estimate_lamports": 50 + i}}},
            "decision": decision, "reasons": [] if decision == "signal" else ["risk_above_60"], "sm_v2": score / 2,
            "deployer": None, "first_buyers": {"independent": {"wallets": 10, "entities": 5}}, "lifecycle": "FIRST_TRADES",
            "features": None, "regime": None}


def test_validation_reports_insufficient_instead_of_inventing_results():
    from app.intel.early.validate import ablate, evaluate

    few = [_vrow(i, "signal", 70, 10.0) for i in range(5)]
    r = evaluate(few)
    assert r["enough_data"] is False and r["signals"]["insufficient"] is True
    assert r["false_positive_rate"] is None and r["ablation"]["full"]["insufficient"] is True
    assert r["manipulation_filter"]["verdict"] == "insufficient data"
    many = [_vrow(i, "signal" if i % 2 else "rejected", 50 + i, (i - 30) * 1.0) for i in range(80)]
    r = evaluate(many, min_score=0)
    assert r["enough_data"] is True and r["ablation"]["full"]["auc_net_positive"] is not None
    assert r["missed_opportunities_ge_50pct"] == 0 and 0 <= r["false_positive_rate"] <= 1
    assert ablate(many[0], "freshness") == pytest.approx(50.0)


def test_validation_loads_shadow_events_with_their_outcomes():
    async def body(sf):
        from app.intel.early.models import EdTokenScore
        from app.intel.early.validate import discovery_leads, load
        from app.intel.models import IntelSignalOutcome, SignalEvent
        from app.intel.store import insert_ignore

        async with sf() as s:
            await insert_ignore(s, EdTokenScore, [{
                "score_key": "k1", "chain": "solana", "token_address": MINT, "as_of": T0, "available_at": T0,
                "version": "es", "early_score": 70.0, "decision": "signal", "reasons": []}], ["score_key"])
            ev = SignalEvent(event_key="e1", strategy_id="shadow:early_discovery_shadow", strategy_version="1.0.0",
                             mode="shadow", decision="signalled", state="TRACKING", state_history=[], chain="solana",
                             token_address=MINT, signal_time=T0)
            s.add(ev)
            await s.flush()
            s.add(IntelSignalOutcome(signal_event_id=ev.id, horizon="24h", horizon_seconds=86400, status="COMPLETE",
                                     outcome_version="o", net_return_pct=12.5))
            ing = Ingestor(settings(), clock=lambda: T0)
            await ing.write(s, [N.Ev("TOKEN_CREATED", "solana", MINT, "pumpportal", T0, tx="c"),
                                N.Ev("POOL_CREATED", "solana", MINT, "dexscreener", T0 + timedelta(seconds=95),
                                     dedupe="first_seen")], [])
            await s.commit()
            return await load(s), await discovery_leads(s, T0 - timedelta(days=1))
    rows, leads = run_db(body)
    assert len(rows) == 1 and rows[0]["outcomes"]["24h"]["net_return_pct"] == 12.5
    assert leads == [95.0]
