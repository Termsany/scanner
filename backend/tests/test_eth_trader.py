"""Ethereum signal trader (app/eth_trader.py): entries, skips, exits on sell quotes, live transaction building.
No network: KyberSwap and the Ethereum RPC are fakes, the key is thrown away."""

import asyncio

from sqlalchemy import select

from app import eth_quotes
from app.config import Settings
from app.eth_trader import NATIVE, EthChain, EthSignalTrader
from app.models import Badge, Chain, LivePosition, Signal, Token
from tests.test_assistant import _Ctx
from tests.test_live import _db


def S(**kw):
    base = dict(eth_trader_mode="dry", eth_trade_usd=50.0, eth_max_open_usd=200.0, eth_max_daily_loss_usd=100.0)
    base.update(kw)
    return Settings(**base)


class FakeChain:
    """1 ETH = $2,000. Buying gives 1,000 tokens per $50; selling all 1,000 tokens fetches `self.value` USD (a part,
    its share of that), or `self.full_value` for the whole lot when set (a broken full-size route)."""

    def __init__(self):
        self.value = 50.0
        self.full_value = None
        self.routes = []

    async def eth_usd(self):
        return 2000.0

    async def route(self, token_in, token_out, amount):
        self.routes.append((token_in, token_out, amount))
        if token_in == NATIVE:
            usd = amount / 1e18 * 2000
            return {"amountIn": str(amount), "amountOut": str(int(usd * 20)), "amountInUsd": str(usd),
                    "gasUsd": "0.1"}
        usd = self.value * amount / 1000
        if self.full_value is not None and amount >= 1000:
            usd = self.full_value
        return {"amountIn": str(amount), "amountOut": "1", "amountOutUsd": str(usd), "gasUsd": "0.1"}


async def _setup(sess, trader, tokens):
    await trader.entries(sess)                       # first run: cursor only
    for t in tokens:
        sess.add(t)
    await sess.flush()
    for t in tokens:
        sess.add(Signal(token_id=t.id, score=85, badge=Badge.strong_alpha, price_usd=1.0, payload={}))
    await sess.commit()


def _tok(addr, **kw):
    kw.setdefault("is_honeypot", False)            # the security APIs answered (unknown is tested on its own)
    return Token(chain=kw.pop("chain", Chain.ethereum), address=addr, symbol=addr[2:6].upper(), **kw)


def test_dry_buys_eligible_signals_and_skips_the_rest(monkeypatch):
    rt = {"0xgood": 0.8, "0xbadrt": 40.0}

    async def fake_rt(token, usd):
        return rt.get(token, 1.0)
    monkeypatch.setattr(eth_quotes, "roundtrip_loss_pct", fake_rt)
    chain, notes = FakeChain(), []

    async def note(t):
        notes.append(t)

    async def body(sess):
        tr = EthSignalTrader(S(), session_factory=lambda: _Ctx(sess), chain=chain, notify=note)
        await _setup(sess, tr, [_tok("0xgood"), _tok("0xhoney", is_honeypot=True), _tok("0xtax", buy_tax=3, sell_tax=4),
                                _tok("0xbadrt"), _tok("solmint", chain=Chain.solana)])
        await tr.entries(sess)
        return (await sess.execute(select(LivePosition))).scalars().all()

    rows = _db(body)
    assert [r.token_address for r in rows] == ["0xgood"]
    p = rows[0]
    assert p.account == "eth" and p.mode == "dry" and p.status == "open" and abs(p.cost_usd - 50.1) < 0.01
    assert p.tokens_raw == "1000" and p.buy_signature.startswith("dry-")
    assert any("✅ Bought $GOOD" in n and "0xgood" in n and "simulated" in n for n in notes)


def test_limits_stop_new_buys(monkeypatch):
    async def fake_rt(token, usd):
        return 1.0
    monkeypatch.setattr(eth_quotes, "roundtrip_loss_pct", fake_rt)

    async def body(sess):
        tr = EthSignalTrader(S(eth_max_open_usd=100.0), session_factory=lambda: _Ctx(sess), chain=FakeChain(),
                             notify=lambda t: asyncio.sleep(0))
        await _setup(sess, tr, [_tok(f"0xc{i}") for i in range(4)])
        await tr.entries(sess)
        return (await sess.execute(select(LivePosition))).scalars().all()

    assert len(_db(body)) == 1                          # $50.1 open, a second $50 would pass $100


def test_take_profit_and_stop_loss_on_sell_quotes(monkeypatch):
    async def fake_rt(token, usd):
        return 1.0
    monkeypatch.setattr(eth_quotes, "roundtrip_loss_pct", fake_rt)
    chain, notes = FakeChain(), []

    async def note(t):
        notes.append(t)

    async def body(sess):
        tr = EthSignalTrader(S(), session_factory=lambda: _Ctx(sess), chain=chain, notify=note)
        await _setup(sess, tr, [_tok("0xwin"), _tok("0xlose")])
        await tr.entries(sess)
        win, lose = (await sess.execute(select(LivePosition).order_by(LivePosition.id))).scalars().all()
        chain.value = 80.0                              # +60% on both: one reading, then the second sells
        await tr.exits(sess)
        first = (win.status, lose.status)
        await tr.exits(sess)
        return first, win, lose

    first, win, lose = _db(body)
    assert first == ("open", "open")
    assert win.status == "closed" and win.exit_reason == "take_profit" and win.pnl_usd > 25
    assert any("💰 Sold $WIN" in n and "take profit" in n for n in notes)

    chain2 = FakeChain()

    async def body2(sess):
        tr = EthSignalTrader(S(), session_factory=lambda: _Ctx(sess), chain=chain2, notify=lambda t: asyncio.sleep(0))
        await _setup(sess, tr, [_tok("0xdrop")])
        await tr.entries(sess)
        chain2.value = 20.0                             # -60%: past the -25% stop; a stop needs two readings
        await tr.exits(sess)
        first = (await sess.execute(select(LivePosition))).scalars().one().status
        await tr.exits(sess)
        return first, (await sess.execute(select(LivePosition))).scalars().one()

    first, p = _db(body2)
    assert first == "open"
    assert p.status == "closed" and p.exit_reason == "stop_loss" and p.pnl_usd < -25


def test_a_broken_full_size_quote_is_not_a_crash(monkeypatch):
    async def fake_rt(token, usd):
        return 1.0
    monkeypatch.setattr(eth_quotes, "roundtrip_loss_pct", fake_rt)
    chain = FakeChain()

    async def body(sess):
        tr = EthSignalTrader(S(), session_factory=lambda: _Ctx(sess), chain=chain, notify=lambda t: asyncio.sleep(0))
        await _setup(sess, tr, [_tok("0xfort")])
        await tr.entries(sess)
        chain.full_value = 0.17                         # the full sale quoted at $0.17, a tenth still at ~$5: broken
        for _ in range(3):
            await tr.exits(sess)
        held = (await sess.execute(select(LivePosition))).scalars().one().status
        chain.full_value, chain.value = None, 0.5       # a real crash: the probe agrees -> sold on the second reading
        await tr.exits(sess)
        await tr.exits(sess)
        return held, (await sess.execute(select(LivePosition))).scalars().one()

    held, p = _db(body)
    assert held == "open"
    assert p.status == "closed" and p.exit_reason == "stop_loss" and p.pnl_usd < -45


def test_live_transaction_is_signed_and_sent_through_flashbots():
    from eth_account import Account

    key = Account.create().key.hex()
    sent = {}

    class FakeRpcChain(FakeChain):
        async def rpc(self, method, params, url=None):
            if method == "eth_getTransactionCount":
                return "0x7"
            if method == "eth_maxPriorityFeePerGas":
                return hex(10 ** 9)
            if method == "eth_getBlockByNumber":
                return {"baseFeePerGas": hex(5 * 10 ** 8)}
            if method == "eth_call":
                sent["simulated"] = params[0]
                return "0x"
            if method == "eth_sendRawTransaction":
                sent["raw"], sent["url"] = params[0], url
                return "0xhash"
            if method == "eth_getTransactionReceipt":
                return {"status": "0x1"}
            raise AssertionError(method)

        async def build(self, q, who):
            return {"routerAddress": "0x" + "11" * 20, "data": "0xabcdef", "transactionValue": "123", "gas": "200000"}

    router = "0x" + "11" * 20

    async def go():
        tr = EthSignalTrader(S(eth_trader_mode="live", eth_private_key=key, eth_rpc_url="https://eth.test",
                               eth_router_allowlist=[router]),
                             session_factory=lambda: None, chain=FakeRpcChain(), notify=lambda t: asyncio.sleep(0))
        h = await tr.send_swap({"amountIn": "123"}, value_wei=123)
        return tr, h

    tr, h = asyncio.run(go())
    assert h == "0xhash" and sent["url"] == "https://rpc.flashbots.net/fast"
    assert sent["raw"].startswith("0x02")                # an EIP-1559 (type 2) transaction
    assert sent["simulated"]["to"] == router and sent["simulated"]["value"] == hex(123)   # simulated before signing
    from eth_account.typed_transactions import TypedTransaction
    from hexbytes import HexBytes
    tx = TypedTransaction.from_bytes(HexBytes(sent["raw"])).as_dict()
    assert tx["maxPriorityFeePerGas"] == 10 ** 9            # the node's 1 gwei is over the 0.1 gwei floor
    assert Account.recover_transaction(sent["raw"]) == tr.address


def test_aggregator_answer_is_untrusted_router_and_value_checked():
    """SEC-07: a spoofed / compromised aggregator answer must not get an arbitrary call or ETH amount signed."""
    import pytest
    from eth_account import Account

    from app.eth_trader import EthError

    key = Account.create().key.hex()
    signed = []

    class Chain(FakeChain):
        def __init__(self, built):
            super().__init__()
            self.built = built

        async def rpc(self, method, params, url=None):
            signed.append(method)
            raise AssertionError("nothing may be sent")

        async def build(self, q, who):
            return self.built

    ok_router = "0x" + "22" * 20
    cases = [
        {"routerAddress": "0x" + "66" * 20, "data": "0x1", "transactionValue": "10", "gas": "200000"},   # unknown
        {"routerAddress": ok_router, "data": "0x1", "transactionValue": str(10 ** 21), "gas": "200000"},  # value
        {"routerAddress": ok_router, "data": "0x1", "transactionValue": "10", "gas": "90000000"},       # gas
    ]
    for built in cases:
        tr = EthSignalTrader(S(eth_trader_mode="live", eth_private_key=key, eth_rpc_url="https://eth.test",
                               eth_router_allowlist=[ok_router]),
                             session_factory=lambda: None, chain=Chain(built), notify=lambda t: asyncio.sleep(0))
        with pytest.raises(EthError):
            asyncio.run(tr.send_swap({"amountIn": "10"}, value_wei=10))
    assert signed == []


def test_broken_eth_price_never_sizes_a_buy():
    """SEC-08: wei = usd / price, so a near-zero quote would size a huge buy."""
    import pytest

    from app.eth_trader import EthError

    class Chain(EthChain):
        def __init__(self):
            self.s = S()

        async def route(self, *a):
            return {"amountInUsd": "0.00001"}            # 1 ETH quoted at $0.001

    with pytest.raises(EthError):
        asyncio.run(Chain().eth_usd())


def test_live_with_a_bad_key_stays_off_instead_of_crashing():
    tr = EthSignalTrader(S(eth_trader_mode="live", eth_private_key="nonsense", eth_rpc_url="https://eth.test"),
                         session_factory=lambda: None, chain=FakeChain())
    assert tr.mode == "off"


def test_kyber_route_and_build_requests():
    import httpx
    import respx

    seen = {}

    async def go():
        with respx.mock:
            respx.get("https://aggregator-api.kyberswap.com/ethereum/api/v1/routes").mock(
                return_value=httpx.Response(200, json={"data": {"routeSummary": {"amountOut": "5"}}}))

            def build(req):
                import json
                seen["body"] = json.loads(req.content)
                return httpx.Response(200, json={"data": {"data": "0x1", "routerAddress": "0xr", "gas": "1"}})
            respx.post("https://aggregator-api.kyberswap.com/ethereum/api/v1/route/build").mock(side_effect=build)
            c = EthChain(S(eth_slippage_bps=300))
            q = await c.route(NATIVE, "0xt", 10)
            b = await c.build(q, "0xme")
            await c.http.aclose()
            return q, b

    q, b = asyncio.run(go())
    assert q == {"amountOut": "5"} and b["routerAddress"] == "0xr"
    assert seen["body"]["slippageTolerance"] == 300 and seen["body"]["sender"] == "0xme"


def test_unknown_honeypot_verdict_is_not_safe():
    """SEC-15: no security data must not read as "not a honeypot" for a real-money buy."""
    async def body(sess):
        tr = EthSignalTrader(S(), session_factory=lambda: _Ctx(sess), chain=FakeChain())
        tok = _tok("0xunknown", is_honeypot=None)
        sess.add(tok)
        await sess.commit()
        return await tr.skip_reason(sess, tok), await tr.skip_reason(sess, _tok("0xknown"))

    why_unknown, _ = _db(body)
    assert why_unknown and "verdict" in why_unknown


def test_send_retries_then_falls_back_to_another_private_relay(monkeypatch):
    """2026-12-12: one Flashbots "mev-share service error" lost the first live buy. The same signed bytes are resent,
    then sent through the next private relay; never through the public RPC."""
    import pytest
    from eth_account import Account

    from app import eth_trader
    from app.eth_trader import EthError

    monkeypatch.setattr(eth_trader, "SEND_RETRY_S", 0.0)
    key = Account.create().key.hex()

    def chain_for(answers):
        sends = []

        class C(FakeChain):
            async def rpc(self, method, params, url=None):
                if method == "eth_getTransactionCount":
                    return "0x0"
                if method == "eth_maxPriorityFeePerGas":
                    return hex(10 ** 9)
                if method == "eth_getBlockByNumber":
                    return {"baseFeePerGas": hex(5 * 10 ** 8)}
                if method == "eth_sendRawTransaction":
                    sends.append((url, params[0]))
                    a = answers.pop(0)
                    if isinstance(a, Exception):
                        raise a
                    return a
                if method == "eth_getTransactionReceipt":
                    return {"status": "0x1"}
                raise AssertionError(method)
        return C(), sends

    def trader(chain):
        return EthSignalTrader(S(eth_trader_mode="live", eth_private_key=key, eth_rpc_url="https://public.test",
                                 eth_send_url="https://fb.test", eth_send_fallback_urls=["https://mevb.test"]),
                               session_factory=lambda: None, chain=chain, notify=lambda t: asyncio.sleep(0))

    err = EthError("eth_sendRawTransaction: {'code': -32000, 'message': '-32000: mev-share service error'}")
    chain, sends = chain_for([err, err, "0xviafallback"])
    assert asyncio.run(trader(chain).send_tx("0x" + "11" * 20, "0x", 0, 21000)) == "0xviafallback"
    assert [u for u, _ in sends] == ["https://fb.test", "https://fb.test", "https://mevb.test"]
    assert len({raw for _, raw in sends}) == 1                  # the same signed transaction every time

    chain, sends = chain_for([err, EthError("already known")])
    h = asyncio.run(trader(chain).send_tx("0x" + "11" * 20, "0x", 0, 21000))
    assert h.startswith("0x") and len(h) == 66                  # its own hash: the first try got through

    chain, sends = chain_for([err] * 4)
    with pytest.raises(EthError, match="failed everywhere"):
        asyncio.run(trader(chain).send_tx("0x" + "11" * 20, "0x", 0, 21000))
    assert "https://public.test" not in {u for u, _ in sends}


def test_stop_is_held_while_the_quote_is_far_under_the_market(monkeypatch):
    """2026-12-02 BUFFETT: a -96% sell quote on a coin still trading normally. A quote under half of the market value
    (DexScreener) doesn't sell; a real crash (the market agrees, or the pool is pulled) does; a disagreement that lasts
    ETH_GUARD_MAX_MINUTES sells anyway."""
    from datetime import datetime, timedelta, timezone

    from app import eth_trader

    async def fake_rt(token, usd):
        return 1.0
    monkeypatch.setattr(eth_quotes, "roundtrip_loss_pct", fake_rt)
    clock = [datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(eth_trader, "_now", lambda: clock[0])

    class MarketChain(FakeChain):
        def __init__(self):
            super().__init__()
            self.px, self.liq = 0.05, 300_000.0          # 1,000 tokens (0 decimals) at $0.05: worth $50

        async def market(self, token):
            return (self.px, self.liq) if self.px else None

        async def decimals(self, token):
            return 0

    def run(steps):
        chain, notes = MarketChain(), []

        async def note(t):
            notes.append(t)

        async def body(sess):
            tr = EthSignalTrader(S(eth_guard_max_minutes=60), session_factory=lambda: _Ctx(sess), chain=chain,
                                 notify=note)
            await _setup(sess, tr, [_tok("0xbuff")])
            await tr.entries(sess)
            out = []
            for step in steps:
                step(chain)
                await tr.exits(sess)
                out.append((await sess.execute(select(LivePosition))).scalars().one().status)
            return out, (await sess.execute(select(LivePosition))).scalars().one()
        return (*_db(body), notes)

    def broken(c):
        c.value = 2.0                                     # quote: $2 for tokens the market values at $50

    def later(minutes):
        def step(c):
            broken(c)
            clock[0] = clock[0] + timedelta(minutes=minutes)
        return step

    # a broken quote: held reading after reading, one notice; sold only once it has lasted an hour
    statuses, p, notes = run([broken, broken, broken, later(30), later(31), broken])
    assert statuses[:5] == ["open"] * 5 and statuses[5] == "closed" and p.exit_reason == "stop_loss"
    assert sum("🛡" in n for n in notes) == 1 and any("selling anyway" in n for n in notes)

    # a real crash: the market price falls with the quote -> the usual two readings
    def crash(c):
        c.value, c.px = 2.0, 0.002
    statuses, p, _ = run([crash, crash])
    assert statuses == ["open", "closed"] and p.exit_reason == "stop_loss"

    # the pool pulled (thin liquidity): no trusted market price -> sold as before
    def rug(c):
        c.value, c.liq = 2.0, 40.0
    statuses, p, _ = run([rug, rug])
    assert statuses == ["open", "closed"]

    # a normal stop (quote and market agree at -40%) is not held
    def dip(c):
        c.value, c.px = 30.0, 0.03
    statuses, _, _ = run([dip, dip])
    assert statuses == ["open", "closed"]


def test_dashboard_settings_apply_on_the_next_step():
    import json

    from app.models import TrackerCursor

    async def body(sess):
        tr = EthSignalTrader(S(eth_trade_usd=35.0, eth_tp_pct=50.0, eth_sl_pct=-25.0), session_factory=lambda: _Ctx(sess),
                             chain=FakeChain(), notify=lambda t: asyncio.sleep(0))
        await tr.load_settings(sess)
        before = (tr.s.eth_trade_usd, tr.s.eth_tp_pct, tr.s.eth_sl_pct)
        sess.add(TrackerCursor(key="eth:settings", value=json.dumps({"trade_usd": 80, "sl_pct": -15, "tp_pct": 9999})))
        await sess.commit()
        await tr.load_settings(sess)
        after = (tr.s.eth_trade_usd, tr.s.eth_tp_pct, tr.s.eth_sl_pct, tr.base.eth_trade_usd)
        (await sess.get(TrackerCursor, "eth:settings")).value = "{}"
        await sess.commit()
        await tr.load_settings(sess)
        return before, after, tr.s.eth_trade_usd

    before, after, reset = _db(body)
    assert before == (35.0, 50.0, -25.0)
    assert after == (80.0, 50.0, -15.0, 35.0)        # an out-of-range stored TP is ignored: the default stays
    assert reset == 35.0


def test_a_swap_that_would_revert_is_requoted_and_never_sent_stale(monkeypatch):
    """2026-12-12 ASTERINU: Flashbots simulated the buy as reverting ("Call failed") and dropped it after ~5 min.
    Each swap is simulated first; a failing one gets a new route and one more try, and a too-low tip is raised."""
    import pytest
    from eth_account import Account

    from app import eth_trader
    from app.eth_trader import EthError, WouldRevert

    real_sleep = asyncio.sleep
    monkeypatch.setattr(eth_trader.asyncio, "sleep", lambda *_: real_sleep(0))
    key = Account.create().key.hex()
    router = "0x" + "11" * 20

    def chain_for(sims):
        log = {"sent": [], "built": 0, "routes": 0}

        class C(FakeChain):
            async def route(self, token_in, token_out, amount):
                log["routes"] += 1
                return await super().route(token_in, token_out, amount)

            async def build(self, q, who):
                log["built"] += 1
                return {"routerAddress": router, "data": "0xabcdef", "transactionValue": q["amountIn"], "gas": "200000"}

            async def balance_of(self, token, owner):
                return 1000 * len(log["sent"])

            async def rpc(self, method, params, url=None):
                if method == "eth_call":
                    if sims.pop(0):
                        return "0x"
                    raise EthError("eth_call: execution reverted: Call failed")
                if method == "eth_getTransactionCount":
                    return "0x0"
                if method == "eth_maxPriorityFeePerGas":
                    return "0x7"                                   # 7 wei, as on 2026-12-12
                if method == "eth_getBlockByNumber":
                    return {"baseFeePerGas": hex(10 ** 8)}
                if method == "eth_sendRawTransaction":
                    log["sent"].append(params[0])
                    return "0xok"
                if method == "eth_getTransactionReceipt":
                    return {"status": "0x1"}
                raise AssertionError(method)
        return C(), log

    def trader(chain):
        return EthSignalTrader(S(eth_trader_mode="live", eth_private_key=key, eth_rpc_url="https://eth.test",
                                 eth_router_allowlist=[router]),
                               session_factory=lambda: None, chain=chain, notify=lambda t: asyncio.sleep(0))

    async def buy(tr):
        from app.models import Signal, Token
        return await tr.buy(_FakeSession(), Token(chain=Chain.ethereum, address="0xaster", symbol="AST"),
                            Signal(id=1, token_id=1, score=85, price_usd=1.0, payload={}))

    chain, log = chain_for([False, True])               # stale first route, fine after a new one
    assert asyncio.run(buy(trader(chain))) is True
    assert log["routes"] == 2 and log["built"] == 2 and len(log["sent"]) == 1
    from eth_account.typed_transactions import TypedTransaction
    from hexbytes import HexBytes
    tx = TypedTransaction.from_bytes(HexBytes(log["sent"][0])).as_dict()
    assert tx["maxPriorityFeePerGas"] == 10 ** 8         # 7 wei raised to the 0.1 gwei floor

    chain, log = chain_for([False, False])              # still failing: nothing sent, a clear error
    with pytest.raises(WouldRevert):
        asyncio.run(buy(trader(chain)))
    assert log["sent"] == []


class _FakeSession:
    def add(self, obj):
        pass

    async def commit(self):
        pass


def test_a_buy_sent_before_a_restart_is_recorded_and_finished_later(monkeypatch):
    """2026-12-12 BATON: the worker restarted while waiting for a buy's receipt; the coins landed but no row existed,
    so nothing would ever sell them. The row is written as "pending" the moment the transaction is sent, and the next
    worker's reconcile() opens it with the wallet's coins (or fails it)."""
    from eth_account import Account

    key = Account.create().key.hex()
    router = "0x" + "11" * 20
    state = {"receipt": None, "balance": 0}

    class C(FakeChain):
        async def build(self, q, who):
            return {"routerAddress": router, "data": "0xab", "transactionValue": q["amountIn"], "gas": "200000"}

        async def balance_of(self, token, owner):
            return state["balance"]

        async def rpc(self, method, params, url=None):
            if method == "eth_call":
                return "0x"
            if method == "eth_getTransactionCount":
                return "0x0"
            if method == "eth_maxPriorityFeePerGas":
                return hex(10 ** 9)
            if method == "eth_getBlockByNumber":
                return {"baseFeePerGas": hex(10 ** 8)}
            if method == "eth_sendRawTransaction":
                return "0xbaton"
            if method == "eth_getTransactionReceipt":
                if state["receipt"] == "stop":
                    raise asyncio.CancelledError()            # the worker is killed while it waits
                return state["receipt"]
            raise AssertionError(method)

    async def body(sess):
        from app.models import Signal
        tr = EthSignalTrader(S(eth_trader_mode="live", eth_private_key=key, eth_rpc_url="https://eth.test",
                               eth_router_allowlist=[router]),
                             session_factory=lambda: _Ctx(sess), chain=C(), notify=lambda t: asyncio.sleep(0))
        tok = _tok("0xbaton")
        sess.add(tok)
        await sess.flush()
        state["receipt"] = "stop"
        try:
            await tr.buy(sess, tok, Signal(id=7, token_id=tok.id, score=80, price_usd=1.0, payload={}))
        except asyncio.CancelledError:
            pass
        p = (await sess.execute(select(LivePosition))).scalars().one()
        before = (p.status, p.buy_signature, p.tokens_raw)
        held = await tr.skip_reason(sess, tok)                 # a pending buy counts as holding the coin
        state["receipt"], state["balance"] = {"status": "0x1"}, 143_351
        await tr.reconcile(sess)
        return before, held, p

    before, held, p = _db(body)
    assert before == ("pending", "0xbaton", "0")
    assert held == "already holding"
    assert p.status == "open" and p.tokens_raw == "143351" and p.cost_usd > 49


def test_lower_case_token_address_is_checksummed_before_signing():
    """2026-12-12 BATON: the approval before the first live sell was refused: the stored token address is lower case."""
    from eth_account import Account

    key = Account.create().key.hex()
    sent = []

    class C(FakeChain):
        async def rpc(self, method, params, url=None):
            if method == "eth_getTransactionCount":
                return "0x1"
            if method == "eth_maxPriorityFeePerGas":
                return hex(10 ** 9)
            if method == "eth_getBlockByNumber":
                return {"baseFeePerGas": hex(10 ** 8)}
            if method == "eth_sendRawTransaction":
                sent.append(params[0])
                return "0xok"
            if method == "eth_getTransactionReceipt":
                return {"status": "0x1"}
            raise AssertionError(method)

    tr = EthSignalTrader(S(eth_trader_mode="live", eth_private_key=key, eth_rpc_url="https://eth.test"),
                         session_factory=lambda: None, chain=C(), notify=lambda t: asyncio.sleep(0))
    token = "0xa8d4681e842b84881f7f63dd8c3799140277edf1"
    assert asyncio.run(tr.send_tx(token, "0x095ea7b3", 0, 80_000)) == "0xok"
    from eth_account.typed_transactions import TypedTransaction
    from hexbytes import HexBytes
    assert HexBytes(TypedTransaction.from_bytes(HexBytes(sent[0])).as_dict()["to"]).hex().lower().removeprefix("0x") \
        == token[2:]


def test_a_coin_sold_by_hand_is_set_aside_not_retried(monkeypatch):
    from eth_account import Account

    async def fake_rt(token, usd):
        return 1.0
    monkeypatch.setattr(eth_quotes, "roundtrip_loss_pct", fake_rt)
    key = Account.create().key.hex()
    notes = []

    class C(FakeChain):
        async def balance_of(self, token, owner):
            return 0                                        # the owner sold it from the wallet

    async def note(t):
        notes.append(t)

    async def body(sess):
        tr = EthSignalTrader(S(eth_trader_mode="live", eth_private_key=key, eth_rpc_url="https://eth.test"),
                             session_factory=lambda: _Ctx(sess), chain=C(), notify=note)
        tok = _tok("0xbaton")
        sess.add(tok)
        await sess.flush()
        sess.add(LivePosition(mode="live", account="eth", token_address="0xbaton", symbol="BATON", leader_wallet="signal:eth",
                              leader_trade_id=1, status="open", cost_usd=35.0, tokens_raw="1000",
                              tokens_bought_raw="1000"))
        await sess.commit()
        tr.chain.value = 80.0                                # past the target: would sell
        for _ in range(3):
            await tr.exits(sess)
        return (await sess.execute(select(LivePosition))).scalars().one()

    p = _db(body)
    assert p.status == "failed" and p.exit_reason == "sold_outside"
    assert sum("no longer in the wallet" in n for n in notes) == 1


def test_a_trade_can_have_its_own_target_and_stop(monkeypatch):
    """Set on the dashboard for one trade (eth:target:<id>); the others keep the general +50% / -25%."""
    import json

    from app import eth_targets
    from app.models import TrackerCursor

    async def fake_rt(token, usd):
        return 1.0
    monkeypatch.setattr(eth_quotes, "roundtrip_loss_pct", fake_rt)
    chain = FakeChain()

    async def body(sess):
        tr = EthSignalTrader(S(eth_tp_pct=50.0, eth_sl_pct=-25.0), session_factory=lambda: _Ctx(sess), chain=chain,
                             notify=lambda t: asyncio.sleep(0))
        await _setup(sess, tr, [_tok("0xown"), _tok("0xgen")])
        await tr.entries(sess)
        own, gen = (await sess.execute(select(LivePosition).order_by(LivePosition.id))).scalars().all()
        sess.add(TrackerCursor(key=eth_targets.key(own.id), value=json.dumps({"tp_pct": 15})))
        await sess.commit()
        chain.value = 60.0                              # +20%: past this trade's +15%, short of the general +50%
        await tr.exits(sess)
        await tr.exits(sess)
        after_tp = (own.status, own.exit_reason, gen.status)
        # a stop above zero locks a profit in: +25% stop, the trade is at +20%
        sess.add(TrackerCursor(key=eth_targets.key(gen.id), value=json.dumps({"sl_pct": 25})))
        await sess.commit()
        await tr.exits(sess)
        await tr.exits(sess)
        return after_tp, (gen.status, gen.exit_reason)

    after_tp, after_sl = _db(body)
    assert after_tp == ("closed", "take_profit", "open")
    assert after_sl == ("closed", "stop_loss")


def test_trade_target_checks():
    import pytest

    from app.eth_targets import TargetError, check, levels

    assert check(None, None, 50, -35) == {}
    assert check(120, None, 50, -35) == {"tp_pct": 120.0}
    assert check(None, 10, 50, -35) == {"sl_pct": 10.0}
    for tp, sl in ((None, 60), (20, 30), (0, None), (None, -100)):
        with pytest.raises(TargetError):
            check(tp, sl, 50, -35)
    assert levels(7, {7: {"sl_pct": -10.0}}, 50, -35) == (50, -10.0) and levels(8, {}, 50, -35) == (50, -35)


def test_a_coin_sold_by_hand_is_closed_from_that_sale(monkeypatch):
    """2026-12-12 ASTERINU: the owner sold the bot's coins together with his own (3x as many) while the trade was
    short of target and stop. The trader notices on its next passes and books its share of that sale."""
    from eth_account import Account

    async def fake_rt(token, usd):
        return 1.0
    monkeypatch.setattr(eth_quotes, "roundtrip_loss_pct", fake_rt)
    key = Account.create().key.hex()
    notes = []
    held = {"n": 1000}

    class C(FakeChain):
        async def balance_of(self, token, owner):
            return held["n"]

        async def rpc(self, method, params):
            q = params[0]
            if q.get("category") == ["erc20"]:
                return {"transfers": [{"hash": "0xBUYFILL", "rawContract": {"value": hex(1000)}},
                                      {"hash": "0xHAND", "rawContract": {"value": hex(4000)},
                                       "metadata": {"blockTimestamp": "2026-12-12T20:18:59.000Z"}}]}
            return {"transfers": [{"hash": "0xHAND", "value": 0.1}, {"hash": "0xOTHER", "value": 5}]}

    async def note(t):
        notes.append(t)

    async def body(sess):
        tr = EthSignalTrader(S(eth_trader_mode="live", eth_private_key=key, eth_rpc_url="https://eth.test"),
                             session_factory=lambda: _Ctx(sess), chain=C(), notify=note)
        sess.add(LivePosition(mode="live", account="eth", token_address="0xaster", symbol="ASTER", leader_wallet="signal:eth",
                              leader_trade_id=1, status="open", cost_usd=35.0, tokens_raw="1000",
                              tokens_bought_raw="1000", buy_signature="0xBUYFILL", fills=[]))
        await sess.commit()
        tr.chain.value = 55.0                                # +10%: nothing to do
        await tr.exits(sess)
        held["n"] = 0                                        # sold from the wallet
        await tr.exits(sess)
        one = (await sess.execute(select(LivePosition))).scalars().one().status
        await tr.exits(sess)
        return one, (await sess.execute(select(LivePosition))).scalars().one()

    one, p = _db(body)
    assert one == "open"                                     # never on one empty reading
    assert p.status == "closed" and p.exit_reason == "manual" and p.tokens_raw == "0"
    assert abs(p.proceeds_usd - 50.0) < 1e-9 and abs(p.pnl_usd - 15.0) < 1e-9      # 1/4 of 0.1 ETH at $2,000
    assert p.fills[-1]["sig"] == "0xhand" and p.fills[-1]["share"] == 0.25
    assert p.closed_at.isoformat().startswith("2026-12-12T20:18:59")
    assert sum("sold from the wallet by hand" in n and "+15.00" in n for n in notes) == 1


def test_a_coin_whose_creator_can_take_holders_coins_is_skipped():
    """2026-12-12 copycat CALYPSO: clean on GoPlus, sold fine, and its creator moved the bot's coins to 0xdead a minute
    after the buy. A transferFrom from the pool, with no allowance, sent from the creator must fail."""
    from app.eth_trader import EthError
    from app.models import SecurityAudit

    calls = []

    class C(FakeChain):
        def __init__(self, backdoor):
            super().__init__()
            self.backdoor = backdoor

        async def balance_of(self, token, owner):
            return 10 ** 24

        async def rpc(self, method, params):
            calls.append(params[0])
            if self.backdoor and params[0]["from"] == "0xcreator":
                return "0x" + "0" * 63 + "1"
            raise EthError("eth_call: execution reverted")

    async def body(sess):
        out = []
        for i, backdoor in enumerate((True, False)):
            tok = _tok(f"0xcoin{i}")
            sess.add(tok)
            await sess.flush()
            sess.add(SecurityAudit(token_id=tok.id, providers=["goplus"], raw={"goplus": {
                "creator_address": "0xCreator", "owner_address": "0x0000000000000000000000000000000000000000",
                "holders": [{"address": "0xCreator"}, {"address": "0xPool"}]}}))
            await sess.commit()
            tr = EthSignalTrader(S(), session_factory=lambda: _Ctx(sess), chain=C(backdoor))
            out.append(await tr._can_take_coins(sess, tok))
        tok = _tok("0xnodata")                              # no security data: no verdict here, the other checks decide
        sess.add(tok)
        await sess.flush()
        out.append(await EthSignalTrader(S(), session_factory=lambda: _Ctx(sess), chain=C(True))._can_take_coins(sess, tok))
        return out

    took, clean, none = _db(body)
    assert took and "can take holders' coins" in took
    assert clean is None and none is None
    sent = calls[0]
    assert sent["from"] == "0xcreator" and sent["data"].startswith("0x23b872dd")    # transferFrom(pool, 0xdead, ...)
    assert sent["data"][10:74].endswith("0xpool"[2:]) and sent["data"][74:138].endswith("dead")


def test_coins_that_leave_the_wallet_with_nothing_back_are_booked_as_taken(monkeypatch):
    from eth_account import Account

    async def fake_rt(token, usd):
        return 1.0
    monkeypatch.setattr(eth_quotes, "roundtrip_loss_pct", fake_rt)
    notes = []

    class C(FakeChain):
        async def balance_of(self, token, owner):
            return 0

        async def rpc(self, method, params):
            if params[0].get("category") == ["erc20"]:
                return {"transfers": [{"hash": "0xDRAIN", "rawContract": {"value": hex(1000)}}]}
            return {"transfers": []}                          # no ETH came back

    async def note(t):
        notes.append(t)

    async def body(sess):
        tr = EthSignalTrader(S(eth_trader_mode="live", eth_private_key=Account.create().key.hex(),
                               eth_rpc_url="https://eth.test"), session_factory=lambda: _Ctx(sess), chain=C(), notify=note)
        sess.add(LivePosition(mode="live", account="eth", token_address="0xfake", symbol="FAKE", leader_wallet="signal:eth",
                              leader_trade_id=1, status="open", cost_usd=41.0, tokens_raw="1000",
                              tokens_bought_raw="1000", buy_signature="0xBUY", fills=[]))
        await sess.commit()
        await tr.exits(sess)
        await tr.exits(sess)
        return (await sess.execute(select(LivePosition))).scalars().one()

    p = _db(body)
    assert p.status == "closed" and p.exit_reason == "taken" and p.pnl_usd == -41.0
    assert len(notes) == 1 and "Taken by the token's contract" in notes[0]
