"""Paper custom-pair coins (app/pair_curve.py): account layouts, sell checks, fills / exits and rows on /paper."""

import asyncio
import struct
import tempfile

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.models import Base, PaperPosition
from app.pair_curve import (Held, PairPaper, classify_quote, coin_problems, parse_curve, parse_mint, quote_problems,
                            token_account_frozen)
from app.solana_pda import TOKEN_2022_PROGRAM, TOKEN_PROGRAM, b58encode

QUOTE = b58encode(bytes([7]) * 32)
CREATOR = b58encode(bytes([9]) * 32)


def S(**kw):
    base = dict(pair_paper_enabled=True, pair_size_usd=50.0, pair_latency_s=2.0, pair_swap_cost_pct=1.0,
                pair_protocol_fee_pct=0.95, pair_creator_fee_pct=0.30, pair_tp_pct=300.0, pair_sl_pct=-50.0,
                pair_max_hold_s=7200.0, pair_grad_exit_extra_pct=3.0, pair_max_open=30, pair_max_depth=2,
                pair_max_launch_pct=10.0, pair_max_creator_launches=3, pair_telegram=False)
    base.update(kw)
    return Settings(**base)


def curve_bytes(v_tok=1_073_000_000e6, v_q=21e8, r_tok=793_100_000e6, quote=QUOTE, depth=0, complete=False,
                mayhem=False, creator_fee_bps=0):
    raw = bytearray(206)
    struct.pack_into("<5Q", raw, 8, int(v_tok), int(v_q), int(r_tok), 0, int(1e15))
    raw[48] = complete
    raw[49:81] = bytes([1]) * 32
    raw[81] = mayhem
    raw[83:115] = bytes(32) if quote is None else __import__("app.solana_pda", fromlist=["x"]).pubkey_bytes(quote)
    struct.pack_into("<Q", raw, 115, creator_fee_bps)
    raw[141] = depth
    raw[174:206] = bytes([9]) * 32
    return bytes(raw)


def mint_bytes(mint_auth=False, freeze=False, decimals=6, exts=()):
    raw = bytearray(82)
    if mint_auth:
        struct.pack_into("<I", raw, 0, 1)
        raw[4:36] = bytes([3]) * 32
    raw[44], raw[45] = decimals, 1
    if freeze:
        struct.pack_into("<I", raw, 46, 1)
        raw[50:82] = bytes([4]) * 32
    if exts:
        raw += bytes(165 - 82) + bytes([1])
        for etype, data in exts:
            raw += struct.pack("<HH", etype, len(data)) + data
    return bytes(raw)


def test_curve_layout():
    c = parse_curve(curve_bytes(depth=1, creator_fee_bps=50))
    assert c["quote_mint"] == QUOTE and c["depth"] == 1 and c["creator"] == CREATOR and c["creator_fee_bps"] == 50
    assert c["v_quote"] == 21e8 and not c["complete"]
    assert parse_curve(curve_bytes(quote=None))["quote_mint"] is None          # SOL pair
    assert parse_curve(curve_bytes()[:150])["quote_mint"] == QUOTE              # older, shorter account


def test_mint_checks():
    clean = parse_mint(mint_bytes(exts=[(18, bytes(64))]), TOKEN_2022_PROGRAM)     # metadata pointer only
    assert clean["decimals"] == 6 and coin_problems(clean) == []
    assert coin_problems(parse_mint(mint_bytes(mint_auth=True, freeze=True), TOKEN_PROGRAM)) == \
        ["mint authority", "freeze authority"]
    fee = bytes(88) + struct.pack("<H", 0) + bytes(16) + struct.pack("<H", 300)
    hook = bytes([5]) * 32 + bytes([6]) * 32
    bad = parse_mint(mint_bytes(exts=[(1, fee), (14, hook), (12, bytes([2]) * 32), (6, bytes([2])),
                                      (26, bytes(32) + bytes([1]))]), TOKEN_2022_PROGRAM)
    assert bad["ext"]["transfer_fee_bps"] == 300
    assert set(coin_problems(bad)) == {"transfer fee", "transfer hook", "permanent delegate", "frozen by default",
                                       "pausable"}
    # a tokenized stock: issuer freeze authority + permanent delegate are normal, a pause is not
    stock = parse_mint(mint_bytes(freeze=True, decimals=8, exts=[(12, bytes([2]) * 32)]), TOKEN_2022_PROGRAM)
    assert quote_problems(stock) == []
    paused = parse_mint(mint_bytes(exts=[(26, bytes([1]) * 32 + bytes([1]))]), TOKEN_2022_PROGRAM)
    assert quote_problems(paused) == ["quote paused"]
    acct = bytearray(165)
    acct[108] = 2
    assert token_account_frozen(bytes(acct)) and not token_account_frozen(None)


def test_classify():
    assert classify_quote("NVDAx", "NVIDIA xStock", 0) == "stock"
    assert classify_quote("TSLAon", "Tesla (Ondo Tokenized)", 0) == "stock"
    assert classify_quote("WBTC", "Wrapped BTC (Wormhole)", 0) == "crypto"
    assert classify_quote("PUMP", "Pump", 0) == "crypto"                  # was read as a stock (2026-12-14)
    assert classify_quote("", "", 0) == "crypto"
    assert classify_quote("USDC", "USD Coin", 0) == "stable"
    assert classify_quote("BCAT", "Anonymous Cat", 1) == "meme"


def test_token_metadata_symbol():
    name, sym = b"NVIDIA xStock", b"NVDAx"
    meta = bytes(64) + struct.pack("<I", len(name)) + name + struct.pack("<I", len(sym)) + sym + struct.pack("<I", 0)
    m = parse_mint(mint_bytes(decimals=8, exts=[(18, bytes(64)), (19, meta)]), TOKEN_2022_PROGRAM)
    assert m["symbol"] == "NVDAx" and m["name"] == "NVIDIA xStock"
    pp = PairPaper(S())
    pp.quote_info[QUOTE] = {"mint": m}
    assert asyncio.run(pp.quote_meta(QUOTE)) == ("NVDAx", "NVIDIA xStock")     # no network needed


def test_rpc_rate_limit_is_retried(monkeypatch):
    import httpx

    import app.pair_curve as pc

    waits = []
    real_sleep = asyncio.sleep

    async def fake_sleep(s):
        waits.append(s)
        await real_sleep(0)

    monkeypatch.setattr(pc.asyncio, "sleep", fake_sleep)

    calls = []

    def handler(req):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(429)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"value": [None]}})

    async def go():
        pp = PairPaper(S(pair_rpc_url="https://rpc.test"))
        pp.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        assert await pp.accounts(["X"]) == {"X": None}
        assert len(calls) == 3 and pp.stats["rpc_429"] == 2 and waits[:2] == [0.5, 1.5]

    asyncio.run(go())


def screen(pp, curve=None, coin=None, quote=None, sym="NVDAx", name="NVIDIA xStock", usd=180.0, mint="M", uri=""):
    c = parse_curve(curve or curve_bytes())
    coin = coin if coin is not None else parse_mint(mint_bytes(), TOKEN_2022_PROGRAM)
    quote = quote if quote is not None else parse_mint(mint_bytes(decimals=8), TOKEN_2022_PROGRAM)
    return pp.screen({"mint": mint, "uri": uri}, c, coin, quote, False, sym, name, usd, 0.0)


def test_screen():
    pp = PairPaper(S())
    assert screen(pp)[0] == "pair_stock"
    assert screen(pp, sym="WBTC", name="Wrapped BTC", mint="B")[0] == "pair_crypto"
    assert screen(pp, curve=curve_bytes(quote=None))[1] == "sol pair"
    usdc = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
    assert screen(pp, curve=curve_bytes(quote=usdc), sym="", name="")[1] == "stablecoin pair"   # solhorse
    assert screen(pp, sym="USDT", name="Tether")[1] == "stablecoin pair"
    assert screen(pp, sym="PUMP", name="Pump", mint="P")[0] == "pair_crypto"
    assert screen(pp, coin=parse_mint(mint_bytes(freeze=True), TOKEN_2022_PROGRAM))[1] == "unsafe: freeze authority"
    assert screen(pp, usd=None)[1] == "no quote price"
    assert screen(pp, curve=curve_bytes(r_tok=650_000_000e6))[1] == "launch bundle"      # 14% bought at launch
    assert screen(pp, curve=curve_bytes(mayhem=True))[1] == "mayhem"
    assert screen(pp, curve=curve_bytes(depth=3))[1] == "too deep"
    assert screen(pp, uri="https://ipfs2.extraction.live/x")[1] == "bundler host"
    assert screen(PairPaper(S(pair_kinds="stock")), sym="WBTC", name="Wrapped BTC")[1] == "kind crypto off"
    pp2 = PairPaper(S(pair_max_creator_launches=2))
    assert [screen(pp2, mint=str(i))[0] for i in range(3)] == ["pair_stock", "pair_stock", None]


def held(pp, v_tok=1_000_000_000.0, v_q=20.0):
    h = Held(strategy="pair_stock", mint="M", symbol="T", curve="C", quote=QUOTE, quote_symbol="NVDAx", kind="stock",
             qdec=8, fee_pct=1.25, decided=0.0, why="paired with NVDAx (stock)")
    h.v_tok, h.v_quote = v_tok, v_q
    pp.quote_usd[QUOTE] = (200.0, 1e18)
    pp.held[("pair_stock", "M")] = h
    return h


def cur(v_tok, v_q, complete=False):
    return parse_curve(curve_bytes(v_tok=v_tok * 1e6, v_q=v_q * 1e8, complete=complete))


def test_fill_after_delay_and_take_profit():
    pp = PairPaper(S())
    h = held(pp)
    pp.on_curve(h, cur(1_000_000_000, 20.0), 1.0)
    assert h.at is None                                        # 1 s: not yet (2 s delay)
    pp.on_curve(h, cur(1_000_000_000, 20.0), 2.0)
    q_in = 50 * 0.99 / 200 * (1 - 0.0125)
    assert abs(h.tokens - 1e9 * q_in / (20 + q_in)) < 1e-3 and pp.opened == [h]
    assert abs(h.market - 20 / 1e9 * 200) < 1e-15
    pp.on_curve(h, cur(700_000_000, 41.0), 4.0)               # spot ~2.9x: under +300%, still held
    assert h.closed is None
    pp.on_curve(h, cur(500_000_000, 45.0), 5.0)               # spot 4.5x (+350%): take profit
    assert h.closed["reason"] == "take_profit" and h.closed["pnl"] > 0


def test_stop_loss_graduation_and_quote_move():
    pp = PairPaper(S())
    h = held(pp)
    pp.on_curve(h, cur(1_000_000_000, 20.0), 2.0)
    pp.quote_usd[QUOTE] = (90.0, 1e18)                         # the stock itself fell 55%
    pp.on_curve(h, cur(1_000_000_000, 20.0), 3.0)
    assert h.closed["reason"] == "stop_loss" and h.closed["pnl"] < -25
    pp2 = PairPaper(S())
    g = held(pp2)
    pp2.on_curve(g, cur(1_000_000_000, 20.0), 2.0)
    pp2.on_curve(g, cur(900_000_000, 25.0, complete=True), 4.0)
    assert g.closed["reason"] == "graduated"


def test_rows_on_paper_and_resume():
    async def go():
        db = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
        engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)
        pp = PairPaper(S())
        h = held(pp)
        pp.on_curve(h, cur(1_000_000_000, 20.0), 2.0)
        async with Session() as s:
            await pp.flush(s)
        async with Session() as s:
            row = (await s.execute(select(PaperPosition))).scalar_one()
            assert row.strategy == "pair_stock" and row.status == "open" and row.size_usd == 50.0
            assert row.features["tokens"] == h.tokens and row.pnl_usd < 0          # fees and impact paid
        pp2 = PairPaper(S())                                    # a restart picks the trade up again
        async with Session() as s:
            await pp2.resume(s)
        r = pp2.held[("pair_stock", "M")]
        assert r.tokens == h.tokens and r.curve == "C" and r.at is not None
        pp.on_curve(h, cur(500_000_000, 45.0), 5.0)
        async with Session() as s:
            await pp.flush(s)
        async with Session() as s:
            row = (await s.execute(select(PaperPosition))).scalar_one()
            assert row.status == "closed" and row.exit_reason == "take_profit" and row.pnl_usd > 0
        assert not pp.held
        await engine.dispose()

    asyncio.run(go())


def test_time_exit_without_a_price():
    """2026-12-15: trades ran up to ~21 h past the 2 h hold while no price came (quote price or curve read)."""
    pp = PairPaper(S())
    h = held(pp)
    pp.on_curve(h, cur(1_000_000_000, 20.0), 2.0)
    pp.on_curve(h, cur(900_000_000, 24.0), 60.0)              # last good price
    last = h.last_usd
    del pp.quote_usd[QUOTE]                                    # Jupiter has no price any more
    pp.step(h, 1000.0)
    assert h.closed is None                                    # inside the hold: wait
    pp.step(h, 2.0 + 7200.0)
    assert h.closed["reason"] == "time" and abs(h.closed["pnl"] - (last - 50.0)) < 1e-9


def test_crash_while_away_is_accepted_after_three_reads():
    pp = PairPaper(S())
    h = held(pp)
    pp.on_curve(h, cur(1_000_000_000, 20.0), 2.0)
    for t in (10.0, 12.0):
        pp.on_curve(h, cur(1_070_000_000, 0.2), t)             # 100x down: refused as a bad read twice
        assert h.closed is None
    pp.on_curve(h, cur(1_070_000_000, 0.2), 14.0)              # third read in a row: real, stop loss
    assert h.closed["reason"] == "stop_loss" and h.closed["pnl"] < -45


def test_emptied_curve_is_graduation_and_failed_poll_still_times_out():
    pp = PairPaper(S())
    h = held(pp)
    pp.on_curve(h, cur(1_000_000_000, 20.0), 2.0)
    pp.on_curve(h, parse_curve(curve_bytes(v_tok=0, v_q=0, complete=True)), 5.0)
    assert h.closed["reason"] == "graduated"

    async def go():
        pp2 = PairPaper(S(pair_max_hold_s=0.0))
        g = held(pp2)
        pp2.on_curve(g, cur(1_000_000_000, 20.0), 2.0)
        g.at = -10.0

        async def boom(keys):
            raise RuntimeError("429")

        async def no_prices(mints, max_age=20.0):
            return None

        pp2.accounts, pp2.refresh_quote_prices = boom, no_prices
        await pp2.poll()
        assert g.closed["reason"] == "time"

    asyncio.run(go())
