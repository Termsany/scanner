"""Paper $5 coins (app/coin5.py): entries, capital back at +100 %, the rest at 70 %, time exit, filters, rows."""

import asyncio
import tempfile

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.coin5 import ALL, FILTERED, Coin5Paper, progress_pct
from app.config import Settings
from app.models import Base, PaperPosition

K = 30.0 * 1_073_000_000          # SOL x tokens on a classic curve


def S(**kw):
    base = dict(coin5_paper_enabled=True, coin5_size_usd=5.0, coin5_latency_s=2.0, coin5_fee_pct=1.25,
                coin5_slippage_pct=1.0, coin5_tx_cost_usd=0.10, coin5_tp_pct=100.0, coin5_exit_progress_pct=70.0,
                coin5_idle_s=2700.0, coin5_max_hold_s=21600.0, coin5_entry_min_pct=10.0, coin5_entry_max_pct=15.0,
                coin5_watch_s=1200.0, coin5_min_holders=15, coin5_max_dev_pct=5.0, coin5_max_top1_pct=8.0,
                coin5_max_sniper_pct=10.0, coin5_max_launch_pct=10.0, coin5_max_creator_launches=3,
                coin5_sample_every=1, coin5_telegram=False)
    base.update(kw)
    return Settings(**base)


def cur(progress=0.0, complete=False, quote=None, mayhem=False):
    """A SOL curve `progress` % along (constant product from 30 SOL / 1.073B tokens)."""
    sold = 793_100_000 * progress / 100
    v_tok = 1_073_000_000 - sold
    return {"v_tok": v_tok * 1e6, "v_quote": K / v_tok * 1e9, "r_tok": (793_100_000 - sold) * 1e6,
            "complete": complete, "mayhem": mayhem, "quote_mint": quote}


def bot(**kw):
    b = Coin5Paper(S(**kw), sol_usd=200.0)
    return b


def create(b, mint="M", now=0.0, **msg):
    b.on_create({"txType": "create", "mint": mint, "bondingCurveKey": "C" + mint, "symbol": "X",
                 "traderPublicKey": "DEV", **msg}, now)
    return b.coins.get(mint)


def test_progress():
    assert progress_pct(793_100_000e6) == 0.0
    assert abs(progress_pct(793_100_000e6 * 0.3) - 70.0) < 1e-9


def test_all_fills_after_latency_capital_back_then_70():
    b = bot(coin5_filtered_enabled=False)
    c = create(b)
    b.on_curve(c, cur(0.5), 1.0)
    assert not b.pos                                   # 2 s latency
    b.on_curve(c, cur(0.5), 2.5)
    p = b.pos[(ALL, "M")]
    assert p.tokens > 0 and b.opened == [p]
    assert b.open_value(p) < 5.0                        # fees, slippage and two transactions paid
    b.on_pos_curve(p, cur(25), 60)                      # price ~ +60 %: nothing
    assert not p.capital_back
    b.on_pos_curve(p, cur(40), 120)                     # ~ +2.2x: capital back
    assert p.capital_back and p.closed is None
    assert abs(p.proceeds - 5.0) < 0.01
    assert 0.3 < p.tokens / p.tokens0 < 0.7
    b.on_pos_curve(p, cur(30), 300)                     # falls back: no stop, no sale at entry
    b.on_pos_curve(p, cur(1), 600)
    assert p.closed is None
    b.on_pos_curve(p, cur(71), 900)
    assert p.closed["reason"] == "curve_70" and p.closed["pnl"] > 0


def test_time_exit_without_capital_back_and_no_stop():
    b = bot(coin5_filtered_enabled=False)
    c = create(b)
    b.on_curve(c, cur(5), 2.5)
    p = b.pos[(ALL, "M")]
    b.on_pos_curve(p, cur(0), 100)                      # big drop: still held (no stop loss)
    assert p.closed is None
    b.on_pos_curve(p, cur(0), 2.5 + 2700)
    assert p.closed["reason"] == "time" and p.closed["pnl"] < 0


def test_graduation_and_rest_max_hold():
    b = bot(coin5_filtered_enabled=False)
    c = create(b)
    b.on_curve(c, cur(0), 2.5)
    p = b.pos[(ALL, "M")]
    b.on_pos_curve(p, cur(50), 10)
    assert p.capital_back
    b.on_pos_curve(p, cur(50), 2.5 + 21600)
    assert p.closed["reason"] == "time"
    b2 = bot(coin5_filtered_enabled=False)
    c2 = create(b2)
    b2.on_curve(c2, cur(0), 2.5)
    p2 = b2.pos[(ALL, "M")]
    b2.on_pos_curve(p2, cur(20, complete=True), 10)
    assert p2.closed["reason"] == "graduated"


def test_custom_pair_and_mayhem_skipped():
    b = bot()
    c = create(b)
    b.on_curve(c, cur(0, quote="Q" * 32), 2.5)
    assert not b.pos
    assert create(b, "N", is_mayhem_mode=True) is None


def test_filtered_window_and_checks():
    b = bot(coin5_all_enabled=False)
    c = create(b)
    started = []
    b._start_check = lambda coin: started.append(coin.mint)
    b.on_curve(c, cur(0.5), 1.0)
    b.on_curve(c, cur(8), 30.0)
    assert not started
    b.on_curve(c, cur(12), 60.0)
    assert started == ["M"] and c.filt_state == "checking"
    # a coin that jumps straight past 15 % is not chased
    j = create(b, "J")
    b.on_curve(j, cur(0), 1.0)
    b.on_curve(j, cur(30), 3.0)
    assert j.filt_state == "done" and started == ["M"]
    # bundle at launch
    d = create(b, "D")
    b.on_curve(d, cur(13), 1.0)          # 10.3 % of the supply bought at our first read
    assert d.filt_state == "done"
    # holders verdicts
    ok = {"holders": 40, "dev_hold_pct": 1.0, "top1_pct": 3.0, "sniper_hold_pct": 0.0}
    assert b.judge(None, ok).startswith("unsafe")
    mint = (bytes(82), "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
    assert b.judge(mint, ok) is None
    assert b.judge(mint, {**ok, "holders": 5}) == "few holders"
    assert b.judge(mint, {**ok, "dev_hold_pct": 9.0}) == "dev holds a lot"
    assert b.judge(mint, {**ok, "top1_pct": 20.0}) == "one big holder"
    assert b.judge(mint, {**ok, "sniper_hold_pct": 30.0}) == "snipers holding"
    assert b.judge(mint, {**ok, "sniper_hold_pct": None}) is None
    assert b.judge(mint, None) == "holders unknown"
    # check passed -> filled after the latency
    c.filt_state, c.filt_due, c.filt_why = "due", 65.0, "40 holders"
    b.on_curve(c, cur(13), 64.0)
    assert (FILTERED, "M") not in b.pos
    b.on_curve(c, cur(13), 66.0)
    assert b.pos[(FILTERED, "M")].features["entry_progress"] == 13.0


def test_serial_creator():
    b = bot(coin5_all_enabled=False)
    for i in range(4):
        c = create(b, f"M{i}")
        b.on_curve(c, cur(0), 1.0)
        assert b.screen(c, 1.0 + i) == (None if i < 3 else "serial creator")


def test_forget_idle_coins():
    b = bot(coin5_all_enabled=False)
    c = create(b)
    b.on_curve(c, cur(1), 1.0)
    b.forget(1300.0)
    assert "M" not in b.coins


def test_rows_partial_and_resume():
    async def go():
        db = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
        engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)
        b = bot(coin5_filtered_enabled=False)
        c = create(b)
        b.on_curve(c, cur(0), 2.5)
        p = b.pos[(ALL, "M")]
        async with Session() as s:
            await b.flush(s)
        b.on_pos_curve(p, cur(45), 30)
        async with Session() as s:
            await b.flush(s)
        async with Session() as s:
            row = (await s.execute(select(PaperPosition))).scalar_one()
            assert row.strategy == ALL and row.status == "open" and row.size_usd == 5.0
            assert abs(row.proceeds_usd - 5.0) < 0.01 and 0.3 < row.remaining_frac < 0.7
            assert row.features["capital_back"] is True
        b2 = bot()
        async with Session() as s:
            await b2.resume(s)
        r = b2.pos[(ALL, "M")]
        assert r.capital_back and abs(r.tokens - p.tokens) < 1e-6 and abs(r.proceeds - p.proceeds) < 1e-9
        b.on_pos_curve(p, cur(75), 60)
        async with Session() as s:
            await b.flush(s)
        async with Session() as s:
            row = (await s.execute(select(PaperPosition))).scalar_one()
            assert row.status == "closed" and row.exit_reason == "curve_70" and row.pnl_usd > 0
            assert row.remaining_frac == 0.0
        assert not b.pos
        await engine.dispose()

    asyncio.run(go())


def test_resumed_trade_keeps_getting_prices_and_exits():
    async def go(sol_usd, read):
        db = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
        engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)
        b = bot(coin5_filtered_enabled=False)
        b.on_curve(create(b), cur(5), 2.5)
        async with Session() as s:
            await b.flush(s)
        b2 = Coin5Paper(S(), sol_usd=sol_usd)
        async with Session() as s:
            await b2.resume(s)
        b2.sol_usd = 200.0
        p = b2.pos[(ALL, "M")]
        if read:
            b2.on_pos_curve(p, cur(20), p.at + 60)      # the first read after the restart moves the price
            assert abs(p.progress - 20) < 1e-6 and p.peak > 10
            b2.on_pos_curve(p, cur(75), p.at + 90)
            assert p.closed["reason"] == "curve_70"
        else:
            b2.step_pos(p, p.at + 2701)                 # curve never readable: still closed on time
            assert p.closed["reason"] == "time"
        await engine.dispose()

    asyncio.run(go(200.0, True))
    asyncio.run(go(0.0, True))                          # SOL price unknown at the restart
    asyncio.run(go(200.0, False))


def test_fresh_creator_first_coin_with_buyers():
    from app.coin5 import FRESH

    b = bot(coin5_all_enabled=False, coin5_filtered_enabled=False)
    b.seeded = True
    started = []
    b._start_fresh = lambda coin: started.append(coin.mint)
    c = create(b, "A", now=0.0, traderPublicKey="NEW")
    assert c.fresh_due == 2.0
    again = create(b, "B", now=5.0, traderPublicKey="NEW")      # same creator's second coin: not fresh
    assert again.fresh_due is None
    b.on_curve(c, cur(1), 1.0)
    assert not started
    b.on_curve(c, cur(1), 2.5)
    assert started == ["A"] and c.fresh_checking
    b.on_curve(c, cur(1), 3.0)                                 # one count at a time
    assert started == ["A"]
    b.fresh_result(c, 6, 3.0)                                  # too few: counted again next poll
    assert c.fresh_due == 6.0 and (FRESH, "A") not in b.pos
    b.forget(4.0)
    assert "A" in b.coins
    b.fresh_result(c, 15, 6.5)
    p = b.pos[(FRESH, "A")]
    assert p.features["buyers"] == 15 and c.fresh_due is None
    # window over without enough buyers
    d = create(b, "D", now=100.0, traderPublicKey="OTHER")
    b.on_curve(d, cur(1), 102.0)
    b.fresh_result(d, 3, 108.0)
    assert d.fresh_due is None and (FRESH, "D") not in b.pos
    b.forget(109.0)
    assert "D" not in b.coins
    # exits are coin5_all's
    b.on_pos_curve(p, cur(75), 60.0)
    assert p.closed["reason"] == "curve_70"


def test_fresh_needs_creator_history():
    b = bot(coin5_fresh_warmup_s=3600.0)
    b.started = 0.0
    assert create(b, "A", now=10.0, traderPublicKey="X").fresh_due is None      # no history yet
    assert create(b, "B", now=3700.0, traderPublicKey="Y").fresh_due is not None
    assert create(b, "C", now=3700.0 + 90000, traderPublicKey="X").fresh_due is not None   # last coin > 24 h ago


def test_fresh_seeded_from_coin5_all_rows():
    async def go():
        db = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
        engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)
        b = bot(coin5_filtered_enabled=False, coin5_fresh_enabled=False)
        b.on_curve(create(b, "M", traderPublicKey="SERIAL"), cur(1), 2.5)
        async with Session() as s:
            await b.flush(s)
        b2 = bot()
        async with Session() as s:
            await b2.seed_creators(s)
        assert b2.seeded
        import time as _t
        now = _t.monotonic()
        assert create(b2, "N", now=now, traderPublicKey="SERIAL").fresh_due is None
        assert create(b2, "O", now=now, traderPublicKey="BRANDNEW").fresh_due is not None
        await engine.dispose()

    asyncio.run(go())


def test_buyers_leave_out_curve_and_creator():
    from app.solana_pda import TOKEN_PROGRAM, associated_token_address, b58encode

    mint, curve, dev = (b58encode(bytes([i]) * 32) for i in (1, 2, 3))
    b = bot(coin5_rpc_url="http://prices", coin5_holders_rpc_url="http://holders")
    c = create(b, mint, traderPublicKey=dev)
    c.curve = curve

    async def rpc(method, params, url=None):
        assert method == "getTokenLargestAccounts"
        assert url == "http://holders"               # not the price RPC: the public one refuses this call
        return {"value": [{"address": associated_token_address(curve, mint, TOKEN_PROGRAM), "uiAmount": 7e8},
                          {"address": associated_token_address(dev, mint, TOKEN_PROGRAM), "uiAmount": 3e7},
                          {"address": "W1", "uiAmount": 1e6}, {"address": "W2", "uiAmount": 2e5},
                          {"address": "W3", "uiAmount": 0}]}

    b._rpc = rpc
    assert asyncio.run(b.buyers(c)) == 2
