"""API, WebSocket, AI fallback and Telegram command tests against a throwaway SQLite DB."""

import os
import tempfile
from datetime import datetime, timedelta, timezone

_tmp = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_tmp}/test.db".replace("\\", "/")
os.environ["REDIS_URL"] = ""
os.environ["LLM_API_KEY"] = ""
os.environ["TELEGRAM_BOT_TOKEN"] = ""
os.environ["WS_POLL_SECONDS"] = "0.2"
os.environ["WS_HEARTBEAT_SECONDS"] = "3600"
os.environ["SMART_ACTIVITY_CHECK_ENABLED"] = "false"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Chain, ScannerRun  # noqa: E402
from app.scanner_worker import Scanner  # noqa: E402
from app.schemas import MarketMetrics, SecurityReport, SmartMoneyInfo  # noqa: E402
from app.scoring_engine import compute_alpha_score  # noqa: E402
from app.telegram_alerts import TelegramAlerts, fmt_usd, render_signal  # noqa: E402

SOL = "So1aNaTestMint1111111111111111111111111pump"
ETH = "0xAbCdEf0000000000000000000000000000000001"


def _metrics(chain: Chain, address: str, symbol: str, **kw) -> MarketMetrics:
    base = dict(chain=chain, address=address, symbol=symbol, name=f"{symbol} Token", pair_address=f"pair-{symbol}",
                liquidity_usd=100_000, volume_h1=80_000, volume_h24=900_000, buys_h1=300, sells_h1=150,
                price_change_m5=2.0, price_change_h1=12.0, price_change_h24=40.0, market_cap=1_000_000,
                price_usd=0.001, pair_created_at=datetime.now(timezone.utc) - timedelta(hours=3))
    base.update(kw)
    return MarketMetrics(**base)


def _safe(chain: Chain, address: str, **kw) -> SecurityReport:
    base = dict(chain=chain, address=address, providers=["test"], is_honeypot=False, is_mintable=False,
                is_freezable=False, lp_locked_pct=100, top10_holders_pct=18, buy_tax=0, sell_tax=0)
    base.update(kw)
    return SecurityReport(**base)


async def _ingest(m: MarketMetrics, sec: SecurityReport, sm: SmartMoneyInfo | None = None,
                  with_run: bool = False) -> int:
    """Same write path the worker uses: persist + maybe_signal."""
    scanner = Scanner(get_settings())
    try:
        sm = sm or SmartMoneyInfo()
        score = compute_alpha_score(m, sec, sm)
        async with SessionLocal() as s:
            token = await scanner.persist(s, m, sec, sm, score)
            await scanner.maybe_signal(s, token, m, score)
            if with_run:
                now = datetime.now(timezone.utc)
                s.add(ScannerRun(started_at=now, finished_at=now, scored=1, signals_emitted=1, ok=True))
            await s.commit()
        return score.total
    finally:
        await scanner.close()


@pytest.fixture(scope="module")
def client():
    """The module's one app lifespan. Tests here use it rather than opening `TestClient(app)` again.

    `app.db.engine` is one process-wide engine. A second lifespan would run on a second event loop while this
    one's SignalHub keeps polling the DB on its own loop, and every lifespan ends with `engine.dispose()`. The
    next first connect after a dispose takes SQLAlchemy's once-only mutex, an asyncio.Lock: when the two loops
    reach it together, the loser waits on a future the other loop resolves, so its startup hangs for good
    (test_live_manual_sell_endpoint, main CI run 47646065301). Run DB coroutines with `client.portal.call`, not
    `asyncio.run`, for the same reason."""
    with TestClient(app) as c:
        c.portal.call(_ingest, _metrics(Chain.solana, SOL, "ALPHA"), _safe(Chain.solana, SOL),
                      SmartMoneyInfo(tracked_wallet_hits=["Fund A"]))                       # 100 -> signal
        c.portal.call(_ingest, _metrics(Chain.ethereum, ETH.lower(), "MID", liquidity_usd=500_000),
                      _safe(Chain.ethereum, ETH.lower(), lp_locked_pct=10))                 # moderate
        c.portal.call(_ingest, _metrics(Chain.solana, "HoneyMint111", "TRAP"),
                      _safe(Chain.solana, "HoneyMint111", is_honeypot=True))                # 0
        yield c


def test_list_sorted_by_score(client):
    r = client.get("/api/tokens")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 3
    scores = [t["alpha_score"] for t in body["items"]]
    assert scores == sorted(scores, reverse=True) and scores[0] == 100 and scores[-1] == 0
    top = body["items"][0]
    assert top["badge"] == "STRONG_ALPHA" and top["badges"]["lp_locked"] is True and top["badges"]["no_mint"] is True


def test_list_filters_and_pagination(client):
    assert client.get("/api/tokens", params={"chain": "ethereum"}).json()["total"] == 1
    assert client.get("/api/tokens", params={"min_score": 50}).json()["total"] == 2
    assert client.get("/api/tokens", params={"min_liquidity": 200_000}).json()["total"] == 1
    assert client.get("/api/tokens", params={"q": "trap"}).json()["items"][0]["symbol"] == "TRAP"
    page = client.get("/api/tokens", params={"page_size": 1, "page": 2}).json()
    assert len(page["items"]) == 1 and page["total"] == 3
    assert client.get("/api/tokens", params={"sort": "liquidity"}).json()["items"][0]["symbol"] == "MID"
    assert client.get("/api/tokens", params={"min_score": 101}).status_code == 422


def test_detail_and_case_insensitive_evm(client):
    r = client.get(f"/api/tokens/ethereum/{ETH}")  # mixed-case input
    assert r.status_code == 200
    d = r.json()
    assert d["token"]["symbol"] == "MID"
    assert d["security"]["lp_locked_pct"] == 10
    assert d["score"]["security"]["components"][1]["passed"] is False
    assert len(d["score_history"]) == 1
    assert client.get("/api/tokens/solana/nope").status_code == 404
    assert client.get("/api/tokens/dogechain/x").status_code == 422


def test_honeypot_detail(client):
    d = client.get("/api/tokens/solana/HoneyMint111").json()
    assert d["score"]["hard_fail"] == "HONEYPOT" and d["token"]["alpha_score"] == 0


def test_ai_analyze_rules_fallback(client):
    r = client.post("/api/ai-analyze", json={"chain": "solana", "address": SOL})
    assert r.status_code == 200
    a = r.json()
    assert a["model"] == "rules-v1" and a["verdict"] == "BULLISH" and len(a["bullets"]) == 3
    trap = client.post("/api/ai-analyze", json={"chain": "solana", "address": "HoneyMint111"}).json()
    assert trap["verdict"] == "AVOID" and "honeypot" in trap["bullets"][0].lower()
    assert client.post("/api/ai-analyze", json={"chain": "base", "address": "0xdead"}).status_code == 404


def test_ai_analyze_inline_metrics(client):
    m = _metrics(Chain.base, "0x" + "1" * 40, "NEW").model_dump(mode="json")
    r = client.post("/api/ai-analyze", json={"chain": "base", "address": m["address"], "metrics": m})
    assert r.status_code == 200 and r.json()["verdict"] in {"AVOID", "NEUTRAL"}  # no security -> not bullish


def test_status_and_signals(client):
    st = client.get("/api/status").json()
    assert st["signals_24h"] == 1 and st["high_alpha_24h"] == 1 and st["live"] is False
    assert st["top_gainer"]["symbol"] == "ALPHA" and st["top_gainer"]["gain_pct"] == 0.0
    sigs = client.get("/api/signals").json()
    assert len(sigs) == 1 and sigs[0]["symbol"] == "ALPHA" and sigs[0]["payload"]["top_reasons"]


def test_chart_falls_back_to_snapshots(client):
    r = client.get(f"/api/tokens/solana/HoneyMint111/chart", params={"interval": "5m"})
    assert r.status_code == 200
    data = r.json()
    assert data["source"] in {"geckoterminal", "snapshots"}
    if data["source"] == "snapshots":
        assert len(data["candles"]) == 1 and data["candles"][0]["close"] == 0.001


def test_websocket_hello_filter_and_live_signal(client):
    with client.websocket_connect("/ws/live-signals") as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello" and hello["recent"][0]["symbol"] == "ALPHA"
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"
        ws.send_json({"type": "subscribe", "chains": ["base"], "min_score": 70})
        assert ws.receive_json()["filters"] == {"chains": ["base"], "min_score": 70}
        ws.send_json({"type": "subscribe", "chains": ["dogechain"]})
        assert ws.receive_json()["type"] == "error"

        addr = "0x" + "2" * 40
        client.portal.call(_ingest, _metrics(Chain.base, addr, "LIVE"), _safe(Chain.base, addr),
                           SmartMoneyInfo(tracked_wallet_hits=["Fund B"]))
        msg = ws.receive_json()
        assert msg["type"] == "signal" and msg["symbol"] == "LIVE" and msg["score"] == 100 and msg["signal_id"]


def test_cycle_signals_arrive_before_scan_complete(client):
    os.environ["WS_POLL_SECONDS"] = "0.2"
    with client.websocket_connect("/ws/live-signals") as ws:
        assert ws.receive_json()["type"] == "hello"
        addr = "0x" + "3" * 40
        client.portal.call(_ingest, _metrics(Chain.bsc, addr, "ORDER"), _safe(Chain.bsc, addr),
                           SmartMoneyInfo(tracked_wallet_hits=["Fund C"]), True)
        seen = []  # earlier fixture signals may still be in flight; only ORDER's position matters
        while "scan_complete" not in seen:
            msg = ws.receive_json()
            seen.append(msg.get("symbol") if msg["type"] == "signal" else msg["type"])
        assert "ORDER" in seen and seen.index("ORDER") < seen.index("scan_complete")


def test_signal_cooldown(client):
    before = len(client.get("/api/signals").json())
    client.portal.call(_ingest, _metrics(Chain.solana, SOL, "ALPHA"), _safe(Chain.solana, SOL),
                       SmartMoneyInfo(tracked_wallet_hits=["Fund A"]))
    assert len(client.get("/api/signals").json()) == before


def test_telegram_render_and_commands(client):
    bot = TelegramAlerts(get_settings().model_copy(update={"telegram_bot_token": "123:test"}))
    try:
        top = client.portal.call(bot.handle_command, "/top solana")
        assert "ALPHA" in top and "TRAP" in top
        card = client.portal.call(bot.handle_command, f"/token {ETH}")
        assert "MID" in card and "Alpha Score" in card
        assert "not found" in client.portal.call(bot.handle_command, "/token 0x" + "9" * 40)
        assert "Unknown chain" in client.portal.call(bot.handle_command, "/top doge")
        assert "Signals 24h" in client.portal.call(bot.handle_command, "/status")
    finally:
        client.portal.call(bot.close)
    sig = client.get("/api/signals").json()[0]["payload"]
    from app.schemas import LiveSignal

    text = render_signal(LiveSignal.model_validate(sig | {"name": "<b>x</b>"}), "https://dash.example")
    assert "&lt;b&gt;x&lt;/b&gt;" in text and "/token/" in text
    assert fmt_usd(0.0000123) == "$0.00001230" and fmt_usd(1_500_000) == "$1.50M"


def test_smart_wallets_endpoint(client):
    body = client.get("/api/smart-wallets").json()
    assert body["items"] == [] and body["enabled_manual"] == 0 and body["enabled_auto"] == 0
    assert client.get("/api/smart-wallets", params={"limit": 0}).status_code == 422


def test_status_telemetry_and_volume_1h_sort(client):
    st = client.get("/api/status").json()
    assert st["security_coverage_pct"] == 100.0  # every seeded token has an audit
    assert "last_cycle_seconds" in st and "last_run_errors" in st
    items = client.get("/api/tokens", params={"sort": "volume_1h"}).json()["items"]
    vols = [t["volume_h1"] for t in items]
    assert vols == sorted(vols, reverse=True)


def test_telegram_track_commands_owner_only(client):
    owner = "4242"
    bot = TelegramAlerts(get_settings().model_copy(update={"telegram_bot_token": "123:test", "telegram_chat_id": owner}))
    wallet = "8vVrVudDd2DvL5jUGFZWDSh95VjhLpeETRAp1kmFnb61"
    try:
        assert "owner's chat" in client.portal.call(bot.handle_command, f"/track solana {wallet}", "999")
        assert "not a valid Solana" in client.portal.call(bot.handle_command, "/track solana 0xabc", owner)
        reply = client.portal.call(bot.handle_command, f"/track solana {wallet} Whale One", owner)
        assert "Tracking" in reply and "Whale One" in reply
        listing = client.portal.call(bot.handle_command, "/tracked", owner)
        assert "Whale One" in listing and "watch-only" in listing and "\n" in listing
        assert "/track" in client.portal.call(bot.handle_command, "/help", owner)
        wallets = client.get("/api/smart-wallets").json()["items"]
        assert any(w["address"] == wallet and w["track_buys"] for w in wallets)
        assert "off" in client.portal.call(bot.handle_command, f"/untrack solana {wallet}", owner)
        assert "No tracked wallets" in client.portal.call(bot.handle_command, "/tracked", owner)
    finally:
        client.portal.call(bot.close)


def test_render_trade_escapes_and_links():
    from app.models import Chain, WalletTrade
    from app.telegram_alerts import render_trade

    t = WalletTrade(chain=Chain.solana, wallet="8vVrVudDd2DvL5jUGFZWDSh95VjhLpeETRAp1kmFnb61", wallet_label="<Whale>",
                    token_address="Mint1", symbol="GEM", name="Gem & Co", tx_hash="sig9", amount=1000,
                    usd_value=500, price_usd=0.5, liquidity_usd=80_000, market_cap=900_000, alpha_score=78,
                    first_buy=True, pair_url="https://dexscreener.com/x")
    text = render_trade(t, "https://scanner.example")
    assert "&lt;Whale&gt;" in text and "Gem &amp; Co" in text and "first buy" in text
    assert "solscan.io/tx/sig9" in text and "/token/solana/Mint1" in text and "Alpha Score <b>78</b>" in text


def test_track_autodetect_deeplink_and_wallet_buttons(client):
    owner = "4242"
    bot = TelegramAlerts(get_settings().model_copy(update={"telegram_bot_token": "123:test", "telegram_chat_id": owner}))
    sol = "6DQAGJT7VZPVBsuG4kn3AvpyHCEi7B2RFFvMZdbqQqqP"
    evm = "0xb5002f252e8153edf930d13f7979fedbbb086401"
    calls = []

    async def fake_call(method, payload, timeout=None):
        calls.append((method, payload))
        return {"ok": True}

    bot._call = fake_call
    try:
        # chain auto-detected from the address; name after it
        r = client.portal.call(bot.handle_command, f"/track {sol} Sniper King", owner)
        assert "on solana" in r and "Sniper King" in r
        # dashboard deep link: /start track_evm_<addr> -> Ethereum + Base + BSC
        r = client.portal.call(bot.handle_command, f"/start track_evm_{evm}", owner)
        assert "ethereum, base, bsc" in r
        assert "owner's chat" in client.portal.call(bot.handle_command, f"/start track_sol_{sol}", "999")

        text, markup = client.portal.call(bot.wallets_menu)
        buttons = [b[0] for b in markup["inline_keyboard"]]
        sol_btn = next(b for b in buttons if "Sniper King" in b["text"])
        assert sol_btn["text"].startswith("✖ Untrack") and sol_btn["callback_data"].startswith("u:")
        # tap Untrack from the owner chat -> tracking off; a watch-only wallet then leaves the menu,
        # while the tracked EVM wallets stay listed with Untrack buttons
        client.portal.call(bot.handle_callback, {"id": "cb1", "data": sol_btn["callback_data"],
                                                 "message": {"chat": {"id": int(owner)}, "message_id": 7}})
        assert ("answerCallbackQuery", {"callback_query_id": "cb1", "text": "Stopped tracking Sniper King"}) in calls
        edited = next(p for m, p in calls if m == "editMessageText")
        labels = [row[0]["text"] for row in edited["reply_markup"]["inline_keyboard"]]
        assert not any("Sniper King" in t for t in labels) and sum(t.startswith("✖ Untrack") for t in labels) == 3
        # someone else tapping a button is refused
        client.portal.call(bot.handle_callback, {"id": "cb2", "data": "t:1", "message": {"chat": {"id": 999}}})
        assert ("answerCallbackQuery", {"callback_query_id": "cb2", "text": "Not allowed"}) in calls
    finally:
        client.portal.call(bot.handle_command, f"/untrack evm {evm}", owner)
        client.portal.call(bot.close)


def test_untrack_from_tracked_menu_and_deeplink(client):
    owner = "4242"
    bot = TelegramAlerts(get_settings().model_copy(update={"telegram_bot_token": "123:test", "telegram_chat_id": owner}))
    sol = "8vVrVudDd2DvL5jUGFZWDSh95VjhLpeETRAp1kmFnb61"
    evm = "0xb5002f252e8153edf930d13f7979fedbbb086401"
    calls = []

    async def fake_call(method, payload, timeout=None):
        calls.append((method, payload))
        return {"ok": True}

    bot._call = fake_call
    try:
        client.portal.call(bot.handle_command, f"/track {sol} Sol Whale", owner)
        client.portal.call(bot.handle_command, f"/track {evm} Evm Whale", owner)
        text, markup = client.portal.call(bot.tracked_menu)
        rows = [r[0] for r in markup["inline_keyboard"]]
        assert len(rows) == 2 and "(base, bsc, ethereum" in text     # EVM address grouped into one button
        evm_btn = next(b for b in rows if "Evm Whale" in b["text"])
        assert evm_btn["text"].startswith("✖ Untrack") and evm_btn["callback_data"].startswith("x:")
        # one tap untracks the EVM address on all three chains and re-renders the tracked list
        client.portal.call(bot.handle_callback, {"id": "c1", "data": evm_btn["callback_data"],
                                                 "message": {"chat": {"id": int(owner)}, "message_id": 3}})
        edited = next(p for m, p in calls if m == "editMessageText")
        assert "Evm Whale" not in edited["text"] and "Sol Whale" in edited["text"]
        # dashboard deep link: /start untrack_sol_<addr>
        r = client.portal.call(bot.handle_command, f"/start untrack_sol_{sol}", owner)
        assert "Buy alerts off" in r
        assert "No tracked wallets" in client.portal.call(bot.tracked_menu)[0]
        assert "owner's chat" in client.portal.call(bot.handle_command, f"/start untrack_sol_{sol}", "999")
    finally:
        client.portal.call(bot.close)


def test_performance_endpoint_and_telegram_text(client):
    body = client.get("/api/performance", params={"hours": 24}).json()
    assert {"overall", "by_score", "by_chain", "recent", "measured", "signals_in_window"} <= set(body)
    bot = TelegramAlerts(get_settings().model_copy(update={"telegram_bot_token": "123:test", "telegram_chat_id": "1"}))
    try:
        text = client.portal.call(bot.handle_command, "/performance 7d", "1")
        assert "Signal performance · last 7d" in text
    finally:
        client.portal.call(bot.close)


def test_signal_alerts_off_sends_only_wallet_alerts(client):
    from sqlalchemy import select as _select

    from app.models import Chain, Signal, WalletTrade

    async def seed():
        async with SessionLocal() as s:
            s.add(WalletTrade(chain=Chain.solana, wallet="W", wallet_label="Whale", token_address="Mint9",
                              symbol="GEM", tx_hash="tx-only-wallet", amount=10, usd_value=500, side="buy",
                              kind="buy", telegram_sent=False))
            await s.commit()
            return (await s.execute(_select(Signal).where(Signal.telegram_sent.is_(False)))).scalars().all()

    unsent_signals = client.portal.call(seed)
    assert unsent_signals  # fixture signals are still pending
    bot = TelegramAlerts(get_settings().model_copy(update={
        "telegram_bot_token": "123:test", "telegram_chat_id": "1", "telegram_signal_alerts": False,
        "telegram_trade_group_seconds": 0}))
    sent = []

    async def fake_send(chat, text, markup=None):
        sent.append(text)
        return True

    bot.send = fake_send
    try:
        client.portal.call(bot.deliver_pending)
        assert sent and all("WALLET" in t for t in sent) and not any("ALPHA" in t and "/100" in t for t in sent)
    finally:
        client.portal.call(bot.close)



def test_wallet_trades_grouped_into_one_alert(client):
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz

    from app.models import Chain, WalletTrade

    old = _dt.now(_tz.utc) - _td(seconds=90)
    bt = _dt(2026, 11, 18, 23, 12, 16, tzinfo=_tz.utc)

    async def seed():
        async with SessionLocal() as s:
            for i, w in enumerate(("WalletA", "WalletB", "WalletC")):
                s.add(WalletTrade(chain=Chain.solana, wallet=w, wallet_label=f"auto {i}", token_address="GrpMint",
                                  symbol="DCTY", name="", tx_hash=f"grp-{i}", amount=100, usd_value=380.0 + i,
                                  price_usd=0.01, liquidity_usd=50_000, side="buy", kind="buy", first_buy=True,
                                  block_time=bt, detected_at=old, telegram_sent=False))
            s.add(WalletTrade(chain=Chain.solana, wallet="WalletD", wallet_label="fresh", token_address="NewMint",
                              symbol="NEW", name="", tx_hash="fresh-1", amount=1, usd_value=200, side="buy",
                              kind="buy", detected_at=_dt.now(_tz.utc), telegram_sent=False))
            await s.commit()

    client.portal.call(seed)
    bot = TelegramAlerts(get_settings().model_copy(update={
        "telegram_bot_token": "123:test", "telegram_chat_id": "1", "telegram_trade_group_seconds": 45}))
    sent = []

    async def fake_send(chat, text, markup=None):
        sent.append(text)
        return True

    bot.send = fake_send
    try:
        client.portal.call(bot.deliver_trades, "1")
        grouped = [t for t in sent if "DCTY" in t]
        assert len(grouped) == 1 and "3 TRACKED WALLETS BOUGHT" in grouped[0] and "$1.1K" in grouped[0]
        assert "Same second" in grouped[0] and grouped[0].count("first buy") == 3
        assert not any("NEW" in t for t in sent)          # 0s old: still waiting for other wallets
    finally:
        client.portal.call(bot.close)


def test_one_wallet_alerts_while_wallet_alerts_are_off(client):
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz

    from app import tg_prefs
    from app.models import SmartWallet, WalletSource, WalletTrade
    from app.telegram_alerts import TelegramAlerts

    addr = "DULX3e6vt1ZpHq3AdCUBZLPZ1CrhApdNKcewMPxZQRXf"
    old = _dt.now(_tz.utc) - _td(seconds=90)

    def trade(wallet, side, n, mint="OneMint"):
        return WalletTrade(chain=Chain.solana, wallet=wallet, wallet_label=f"label {wallet[:5]}", token_address=mint,
                           symbol="ONEW", name="", tx_hash=f"one-{n}", amount=1, usd_value=100, side=side, kind=side,
                           detected_at=old, telegram_sent=False)

    async def add(*rows):
        async with SessionLocal() as s:
            s.add_all(rows)
            await s.commit()

    async def prefs(**kw):
        async with SessionLocal() as s:
            await tg_prefs.set_prefs(s, kw)
            await s.commit()

    bot = TelegramAlerts(get_settings().model_copy(update={
        "telegram_bot_token": "123:test", "telegram_chat_id": "1", "telegram_trade_group_seconds": 45}))
    sent = []

    async def fake_send(chat, text, markup=None):
        sent.append(text)
        return True

    bot.send = fake_send
    call = client.portal.call
    try:
        call(lambda: prefs(wallet_buys=False, wallet_sells=False))
        assert "not tracked" in call(bot.handle_command, f"/notify {addr}", "1")
        call(lambda: add(SmartWallet(chain=Chain.solana, address=addr, label="dulx", source=WalletSource.manual,
                                     enabled=False, track_buys=True)))
        assert "owner" in call(bot.handle_command, f"/notify {addr}", "999")
        assert "alerts on" in call(bot.handle_command, f"/notify {addr}", "1")
        assert addr in call(bot.handle_command, "/notify", "1")
        call(lambda: add(trade(addr, "buy", 1), trade("OtherWallet", "buy", 2), trade(addr, "sell", 3),
                         trade("OtherWallet", "sell", 4, mint="OtherMint")))
        call(bot.deliver_trades, "1")
        assert len(sent) == 2 and all("label DULX3" in t and "label Other" not in t for t in sent)
        sent.clear()
        assert "general" in call(bot.handle_command, f"/notify {addr} off", "1")
        call(lambda: add(trade(addr, "buy", 5)))
        call(bot.deliver_trades, "1")
        assert sent == []
    finally:
        call(lambda: prefs(wallet_buys=True, wallet_sells=True))
        call(bot.close)


def test_live_dashboard_requires_password(client, monkeypatch):
    from app.api import live as live_api

    s = get_settings()
    live_api._fails.clear()
    c = client
    monkeypatch.setattr(s, "live_dashboard_password", None)
    assert c.get("/api/live").status_code == 404           # page disabled until a password is set
    monkeypatch.setattr(s, "live_dashboard_password", "s3cret-pass")
    assert c.get("/api/live").status_code == 401
    assert c.get("/api/live", headers={"X-Live-Password": "nope"}).status_code == 401
    r = c.get("/api/live", headers={"X-Live-Password": "s3cret-pass"})
    assert r.status_code == 200 and r.json()["paused"] is False and r.json()["accounts"][0]["open"] == []
    r = c.post("/api/live/pause", json={"paused": True}, headers={"X-Live-Password": "s3cret-pass"})
    assert r.status_code == 200
    assert c.get("/api/live", headers={"X-Live-Password": "s3cret-pass"}).json()["paused"] is True
    assert c.post("/api/live/pause", json={"paused": False}).status_code == 401
    for _ in range(10):
        c.get("/api/live", headers={"X-Live-Password": "wrong"})
    assert c.get("/api/live", headers={"X-Live-Password": "s3cret-pass"}).status_code == 429   # locked out
    live_api._fails.clear()


def test_live_manual_sell_endpoint(client, monkeypatch):
    from app.api import live as live_api
    from app.models import LivePosition

    s = get_settings()
    live_api._fails.clear()
    monkeypatch.setattr(s, "live_dashboard_password", "pw-123")
    monkeypatch.setattr(s, "live_mode", "dry")

    async def mk():
        async with SessionLocal() as ses:
            p = LivePosition(mode="dry", token_address="T1", symbol="T1", leader_wallet="L", leader_trade_id=1,
                             status="open", cost_usd=20.0, tokens_raw="100")
            ses.add(p)
            await ses.commit()
            return p.id

    c = client
    pid = c.portal.call(mk)
    h = {"X-Live-Password": "pw-123"}
    assert c.post(f"/api/live/positions/{pid}/sell", json={"share": 1.0}).status_code == 401
    r = c.post(f"/api/live/positions/{pid}/sell", json={"share": 1.0}, headers=h)
    assert r.status_code == 200 and r.json()["queued"]
    assert c.post(f"/api/live/positions/{pid}/sell", json={"share": 0.5}, headers=h).status_code == 409
    opened = c.get("/api/live", headers=h).json()["accounts"][0]["open"]
    assert any(p["id"] == pid and p["manual_sell_frac"] == 1.0 for p in opened)
    live_api._fails.clear()


def test_live_values_open_positions_at_live_prices(client, monkeypatch):
    from app.api import live as live_api
    from app.live import SOL_MINT
    from app.models import LivePosition, TrackerCursor

    s = get_settings()
    live_api._fails.clear()
    live_api._cache.clear()
    monkeypatch.setattr(s, "live_dashboard_password", "pw-9")
    monkeypatch.setattr(s, "live_mode", "dry")

    async def prices(http, mints):
        return {"VAL1": {"usd": 0.002, "decimals": 6}, SOL_MINT: {"usd": 100.0, "decimals": 9}}

    async def balances(http, pubkeys):
        return {pk: 1.5 for pk in pubkeys}

    monkeypatch.setattr(live_api, "jupiter_prices", prices)
    monkeypatch.setattr(live_api, "sol_balances", balances)

    async def mk():
        async with SessionLocal() as ses:
            # 20,000 tokens left (6 decimals) at $0.002 = $40 now; $10 already sold; cost $20 -> +$30
            ses.add(LivePosition(mode="dry", token_address="VAL1", symbol="VAL", leader_wallet="L",
                                 leader_trade_id=1, status="open", cost_usd=20.0, proceeds_usd=10.0,
                                 tokens_raw=str(20_000 * 10**6)))
            row = await ses.get(TrackerCursor, "live:pubkey")
            if row is None:
                ses.add(TrackerCursor(key="live:pubkey", value="PK1"))
            await ses.commit()

    c = client
    c.portal.call(mk)
    d = c.get("/api/live", headers={"X-Live-Password": "pw-9"}).json()
    main = d["accounts"][0]
    p = next(x for x in main["open"] if x["token_address"] == "VAL1")
    assert abs(p["value_usd"] - 40.0) < 1e-6 and abs(p["unrealized_usd"] - 30.0) < 1e-6
    assert abs(p["unrealized_pct"] - 150.0) < 1e-6
    assert d["sol_usd"] == 100.0 and main["sol_balance"] == 1.5 and main["sol_balance_usd"] == 150.0
    assert "leader_activity" in d and "updated_at" in d
    live_api._fails.clear()
    live_api._cache.clear()


def test_accounts_page_create_edit_and_guards(client, monkeypatch):
    from cryptography.fernet import Fernet

    from app.api import live as live_api

    s = get_settings()
    live_api._fails.clear()
    monkeypatch.setattr(s, "live_dashboard_password", "s3cret-pass")
    h = {"X-Live-Password": "s3cret-pass"}
    leader = "BCyNgSB1njYWrjHubBc56UXqDqzc4ixk8UHPhGbTQ5aQ"
    new = {"name": "Alpha", "size_usd": 25, "max_open_usd": 200, "max_daily_loss_usd": 80,
           "take_capital_at_pct": 100, "leaders": [{"wallet": leader, "unconditional": True}]}
    c = client
    assert c.get("/api/live/accounts").status_code == 401
    r = c.get("/api/live/accounts", headers=h)
    assert r.status_code == 200 and r.json()["can_store_keys"] is False
    assert any(a["name"] == "main" for a in r.json()["accounts"])
    monkeypatch.setattr(s, "live_key_encryption_key", None)
    assert c.post("/api/live/accounts", json=new, headers=h).status_code == 400       # nowhere to keep keys
    monkeypatch.setattr(s, "live_key_encryption_key", Fernet.generate_key().decode())
    r = c.post("/api/live/accounts", json=new, headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["account"]["name"] == "alpha" and body["secret"] and body["account"]["pubkey"]
    assert "key_enc" not in body["account"]
    listed = [a for a in c.get("/api/live/accounts", headers=h).json()["accounts"] if a["name"] == "alpha"][0]
    assert body["secret"] not in str(listed)
    assert c.post("/api/live/accounts", json=new, headers=h).status_code == 400       # duplicate name
    bad = {**new, "name": "beta", "max_open_usd": 10}
    assert c.post("/api/live/accounts", json=bad, headers=h).status_code == 400       # budget < one entry
    bad = {**new, "name": "beta", "leaders": [{"wallet": "nope"}]}
    assert c.post("/api/live/accounts", json=bad, headers=h).status_code == 400
    r = c.patch("/api/live/accounts/alpha", headers=h, json={
        "paused": True, "size_usd": 30, "take_capital_off": True,
        "leaders": [{"wallet": leader, "size_usd": 40}]})
    assert r.status_code == 200, r.text
    a = r.json()["account"]
    assert a["paused"] and a["size_usd"] == 30 and a["take_capital_at_pct"] is None
    assert a["leaders"][0]["size_usd"] == 40 and a["leaders"][0]["unconditional"] is False
    assert c.patch("/api/live/accounts/alpha", headers=h, json={"enabled": False}).json()["account"]["enabled"] is False
    assert c.patch("/api/live/accounts/nope", headers=h, json={}).status_code == 404
    live_api._fails.clear()


def test_leader_toggle_endpoint_and_close_positions(client, monkeypatch):
    from cryptography.fernet import Fernet

    from app.api import live as live_api
    from app.models import LivePosition

    s = get_settings()
    live_api._fails.clear()
    monkeypatch.setattr(s, "live_dashboard_password", "s3cret-pass")
    monkeypatch.setattr(s, "live_key_encryption_key", Fernet.generate_key().decode())
    h = {"X-Live-Password": "s3cret-pass"}
    leader = "BCyNgSB1njYWrjHubBc56UXqDqzc4ixk8UHPhGbTQ5aQ"
    c = client
    r = c.post("/api/live/accounts", headers=h, json={"name": "togl", "size_usd": 10, "max_open_usd": 100,
                                                      "max_daily_loss_usd": 50, "leaders": [{"wallet": leader}]})
    assert r.status_code == 200, r.text
    assert r.json()["account"]["leaders"][0]["enabled"] is True

    async def add():
        async with SessionLocal() as ses:
            for mint in ("TG1", "TG2"):
                ses.add(LivePosition(mode=s.live_mode, account="togl", token_address=mint, symbol=mint,
                                     leader_wallet=leader, leader_trade_id=1, status="open", cost_usd=10))
            await ses.commit()
    c.portal.call(add)
    acct = [a for a in c.get("/api/live/accounts", headers=h).json()["accounts"] if a["name"] == "togl"][0]
    assert acct["open_by_leader"] == {leader: 2}

    assert c.post("/api/live/accounts/togl/leaders/toggle", json={"wallet": leader, "enabled": False}).status_code == 401
    assert c.post("/api/live/accounts/togl/leaders/toggle", headers=h,
                  json={"wallet": "Nope1111111111111111111111111111111111111", "enabled": False}).status_code == 404
    r = c.post("/api/live/accounts/togl/leaders/toggle", headers=h, json={"wallet": leader, "enabled": False})
    assert r.status_code == 200 and r.json()["closing"] == 0
    assert r.json()["account"]["leaders"][0]["enabled"] is False
    r = c.post("/api/live/accounts/togl/leaders/toggle", headers=h,
               json={"wallet": leader, "enabled": False, "close_positions": True})
    assert r.json()["closing"] == 2

    async def fracs():
        from sqlalchemy import select
        async with SessionLocal() as ses:
            return [p.manual_sell_frac for p in (await ses.execute(
                select(LivePosition).where(LivePosition.account == "togl"))).scalars().all()]
    assert c.portal.call(fracs) == [1.0, 1.0]
    r = c.post("/api/live/accounts/togl/leaders/toggle", headers=h, json={"wallet": leader, "enabled": True})
    assert r.json()["account"]["leaders"][0]["enabled"] is True
    live_api._fails.clear()


def test_leader_max_chase_is_saved_and_checked(client, monkeypatch):
    from cryptography.fernet import Fernet

    from app.api import live as live_api

    s = get_settings()
    live_api._fails.clear()
    monkeypatch.setattr(s, "live_dashboard_password", "s3cret-pass")
    monkeypatch.setattr(s, "live_key_encryption_key", Fernet.generate_key().decode())
    h = {"X-Live-Password": "s3cret-pass"}
    leader = "BCyNgSB1njYWrjHubBc56UXqDqzc4ixk8UHPhGbTQ5aQ"
    body = {"name": "chs", "size_usd": 10, "max_open_usd": 100, "max_daily_loss_usd": 50,
            "leaders": [{"wallet": leader, "max_chase_pct": -5}]}
    c = client
    assert c.post("/api/live/accounts", headers=h, json=body).status_code == 400
    body["leaders"][0]["max_chase_pct"] = 30
    r = c.post("/api/live/accounts", headers=h, json=body)
    assert r.status_code == 200 and r.json()["account"]["leaders"][0]["max_chase_pct"] == 30
    r = c.patch("/api/live/accounts/chs", headers=h, json={"leaders": [{"wallet": leader}]})
    assert r.json()["account"]["leaders"][0]["max_chase_pct"] is None        # empty = account default
    # saving the account keeps a wallet that was switched off, off
    c.post("/api/live/accounts/chs/leaders/toggle", headers=h, json={"wallet": leader, "enabled": False})
    saved = c.get("/api/live/accounts", headers=h).json()["accounts"]
    leaders = [a for a in saved if a["name"] == "chs"][0]["leaders"]
    r = c.patch("/api/live/accounts/chs", headers=h, json={"size_usd": 12, "leaders": leaders})
    assert r.json()["account"]["leaders"][0]["enabled"] is False
    live_api._fails.clear()


def test_price_orders_place_list_and_cancel(client, monkeypatch):
    from app.api import live as live_api

    s = get_settings()
    live_api._fails.clear()
    monkeypatch.setattr(s, "live_dashboard_password", "pw-ord")
    monkeypatch.setattr(s, "live_mode", "dry")
    mint = "HuN5y4fJU7LNkaPjV9LhxkY7LUwpynW7yhL4qoVhpump"

    async def meta(http, mints):
        return {mint: {"symbol": "HUN", "price": 1.3}}

    monkeypatch.setattr(live_api, "token_meta", meta)
    from app import orders as orders_mod

    async def not_blocked(*a, **k):        # this test is about placing / listing / cancelling, not the pause
        return None                        # (an earlier test may leave the shared global pause on)

    monkeypatch.setattr(orders_mod, "buy_block", not_blocked)
    h = {"X-Live-Password": "pw-ord"}
    body = {"account": "main", "mint": mint, "condition": "below", "trigger_price": 1.0, "amount_usd": 20,
            "target_price": 2.0, "target_share": 0.5, "stop_price": 0.8, "expires_hours": 24}
    c = client
    assert c.post("/api/live/orders", json=body).status_code == 401
    r = c.post("/api/live/orders", json=body, headers=h)
    assert r.status_code == 200, r.text
    o = r.json()["order"]
    assert (o["symbol"], o["status"], o["max_over_pct"], o["then_target_share"]) == ("HUN", "open", 5.0, 0.5)
    bad = c.post("/api/live/orders", json={**body, "trigger_price": 1.5}, headers=h)       # price already below
    assert bad.status_code == 400 and "already" in bad.json()["detail"]
    assert c.post("/api/live/orders", json={**body, "account": "nope"}, headers=h).status_code == 404
    assert [x["id"] for x in c.get("/api/live/orders", headers=h).json()["orders"]] == [o["id"]]
    assert c.post(f"/api/live/orders/{o['id']}/cancel", headers=h).status_code == 200
    assert c.post(f"/api/live/orders/{o['id']}/cancel", headers=h).status_code == 409
    assert c.get("/api/live/orders", headers=h).json()["orders"] == []
    assert c.get("/api/live/orders?all=true", headers=h).json()["orders"][0]["status"] == "cancelled"
    live_api._fails.clear()


def test_price_orders_are_refused_while_buys_are_paused(client, monkeypatch):
    from app.api import live as live_api
    from app.db import SessionLocal
    from app.live import set_paused

    s = get_settings()
    live_api._fails.clear()
    monkeypatch.setattr(s, "live_dashboard_password", "pw-ord2")
    monkeypatch.setattr(s, "live_mode", "dry")
    mint = "HuN5y4fJU7LNkaPjV9LhxkY7LUwpynW7yhL4qoVhpump"

    async def meta(http, mints):
        return {mint: {"symbol": "HUN", "price": 1.3}}

    async def pause(v):
        async with SessionLocal() as ss:
            await set_paused(ss, v)
            await ss.commit()

    monkeypatch.setattr(live_api, "token_meta", meta)
    h = {"X-Live-Password": "pw-ord2"}
    body = {"account": "main", "mint": mint, "condition": "below", "trigger_price": 1.0, "amount_usd": 20}
    c = client
    c.portal.call(pause, False)                 # start from a known state: other tests share the flag
    r = c.post("/api/live/orders", json=body, headers=h)
    assert r.status_code == 200, r.text
    oid = r.json()["order"]["id"]
    c.portal.call(pause, True)
    try:
        r = c.post("/api/live/orders", json=body, headers=h)
        assert r.status_code == 409 and "paused" in r.json()["detail"]
        # cancelling still works while paused
        assert c.post(f"/api/live/orders/{oid}/cancel", headers=h).status_code == 200
    finally:
        c.portal.call(pause, False)
    assert c.post("/api/live/orders", json=body, headers=h).status_code == 200
    live_api._fails.clear()


def test_scorecard_lists_copied_wallets_and_scores_an_address(client, monkeypatch):
    from cryptography.fernet import Fernet

    from app import wallet_scout
    from app.api import live as live_api
    from app.models import WalletScore

    s = get_settings()
    live_api._fails.clear()
    monkeypatch.setattr(s, "live_dashboard_password", "s3cret-pass")
    monkeypatch.setattr(s, "live_key_encryption_key", Fernet.generate_key().decode())
    h = {"X-Live-Password": "s3cret-pass"}
    leader = "C7dbXbgrRiLkhvtQDCJkiLj1NShARZGrQ21Rz2DwtqW1"
    other = "GCZuKXmLZ3QgXsA7AE3fCtMLBUG6L78QUUrAaGpL5ibk"

    async def fake_score(session, wallet, settings=None, scout=None):
        row = await session.get(WalletScore, wallet) or WalletScore(address=wallet)
        row.metrics, row.checks, row.passed, row.reason = {"closed": 20, "t_stat": 2.1}, [
            {"key": "t_stat", "ok": True, "label": "t-stat 2.10"}], True, "20 trades"
        session.add(row)
        await session.commit()
        return row

    monkeypatch.setattr(wallet_scout, "score_wallet", fake_score)
    c = client
    r = c.post("/api/live/accounts", headers=h, json={"name": "scorec", "size_usd": 10, "max_open_usd": 100,
                                                      "max_daily_loss_usd": 50,
                                                      "leaders": [{"wallet": leader, "label": "speedy"}]})
    assert r.status_code == 200, r.text
    assert c.get("/api/live/scorecard").status_code == 401
    rows = {w["address"]: w for w in c.get("/api/live/scorecard", headers=h).json()["wallets"]}
    assert rows[leader]["label"] == "speedy" and rows[leader]["accounts"][0]["account"] == "scorec"
    assert c.post("/api/live/scorecard", headers=h, json={"wallet": "not-an-address"}).status_code == 400
    r = c.post("/api/live/scorecard", headers=h, json={"wallet": other})
    assert r.status_code == 200 and r.json()["passed"] is True and r.json()["checks"][0]["key"] == "t_stat"
    rows = {w["address"]: w for w in c.get("/api/live/scorecard", headers=h).json()["wallets"]}
    assert rows[other]["score"]["metrics"]["t_stat"] == 2.1 and rows[other]["accounts"] == []


def test_curve_bots_switch_and_entry_per_trade(client, monkeypatch):
    from app.api import live as live_api

    s = get_settings()
    live_api._fails.clear()
    monkeypatch.setattr(s, "live_dashboard_password", "s3cret-pass")
    h = {"X-Live-Password": "s3cret-pass"}
    c = client
    assert c.get("/api/live/curve-bots").status_code == 401
    d = c.get("/api/live/curve-bots", headers=h).json()
    names = {r["name"] for r in d["rules"]}
    assert "curve_fast34" in names and "curve_70" not in names
    main = next(a for a in d["accounts"] if a["name"] == "main")
    assert main["bots"]["curve_fast34"]["enabled"] is False
    r = c.put("/api/live/curve-bots/main/curve_fast34", headers=h, json={"enabled": True, "size_usd": 15})
    assert r.status_code == 200, r.text
    r = c.put("/api/live/curve-bots/main/curve_fast19", headers=h, json={"enabled": True})
    assert r.status_code == 200
    main = next(a for a in c.get("/api/live/curve-bots", headers=h).json()["accounts"] if a["name"] == "main")
    assert main["bots"]["curve_fast34"]["enabled"] and main["bots"]["curve_fast34"]["size_usd"] == 15
    assert main["bots"]["curve_fast19"]["enabled"] and main["bots"]["curve_fast19"]["size_usd"] is None
    assert c.put("/api/live/curve-bots/main/curve_70", headers=h, json={"enabled": True}).status_code == 400
    assert c.put("/api/live/curve-bots/main/curve_fast34", headers=h,
                 json={"enabled": True, "size_usd": 0}).status_code == 400
    assert c.put("/api/live/curve-bots/nope/curve_fast34", headers=h, json={"enabled": True}).status_code == 404
    r = c.put("/api/live/curve-bots/main/curve_fast34", headers=h,
              json={"enabled": True, "size_usd": 15, "exit_at": 80, "tp_pct": 100})
    assert r.status_code == 200 and "exit at 80% of the curve" in r.json()["message"]
    main = next(a for a in c.get("/api/live/curve-bots", headers=h).json()["accounts"] if a["name"] == "main")
    assert main["bots"]["curve_fast34"]["exit_at"] == 80 and main["bots"]["curve_fast34"]["tp_pct"] == 100
    assert c.put("/api/live/curve-bots/main/curve_fast34", headers=h,
                 json={"enabled": True, "exit_at": 20}).status_code == 400          # under the entry level
    assert c.put("/api/live/curve-bots/main/curve_fast34", headers=h,
                 json={"enabled": True, "tp_pct": 0}).status_code == 400
    c.put("/api/live/curve-bots/main/curve_fast19", headers=h, json={"enabled": False})
    acct = next(a for a in c.get("/api/live/accounts", headers=h).json()["accounts"] if a["name"] == "main")
    assert acct["curve_bots"]["curve_fast19"]["enabled"] is False
    # an old page saving "none" doesn't touch the bots
    c.patch("/api/live/accounts/main", headers=h, json={"curve_strategy": "none"})
    acct = next(a for a in c.get("/api/live/accounts", headers=h).json()["accounts"] if a["name"] == "main")
    assert acct["curve_bots"]["curve_fast34"]["enabled"] is True
    live_api._fails.clear()


def test_paper_switch_pause_and_hide(client, monkeypatch):
    from app.api import live as live_api

    s = get_settings()
    live_api._fails.clear()
    monkeypatch.setattr(s, "live_dashboard_password", "s3cret-pass")
    h = {"X-Live-Password": "s3cret-pass"}
    c = client
    assert c.post("/api/live/paper/curve_70/switch", json={"paused": True}).status_code == 401
    assert c.post("/api/live/paper/nope/switch", headers=h, json={"paused": True}).status_code == 404
    assert c.post("/api/live/paper/curve_70/switch", headers=h, json={"paused": True, "hidden": True}).status_code == 200
    st = next(x for x in c.get("/api/paper").json()["strategies"] if x["name"] == "curve_70")
    assert st["paused"] is True and st["hidden"] is True
    c.post("/api/live/paper/curve_70/switch", headers=h, json={"hidden": False})
    st = next(x for x in c.get("/api/paper").json()["strategies"] if x["name"] == "curve_70")
    assert st["paused"] is True and st["hidden"] is False
    live_api._fails.clear()


def test_paper_switch_all(client, monkeypatch):
    from app.api import live as live_api

    s = get_settings()
    live_api._fails.clear()
    monkeypatch.setattr(s, "live_dashboard_password", "s3cret-pass")
    h = {"X-Live-Password": "s3cret-pass"}
    c = client
    assert c.post("/api/live/paper/switch-all", json={"paused": True}).status_code == 401
    r = c.post("/api/live/paper/switch-all", headers=h, json={"paused": True})
    assert r.status_code == 200 and r.json()["strategies"] > 0
    sts = c.get("/api/paper").json()["strategies"]
    assert all(x["paused"] for x in sts) and {"pair_stock", "coin5_all", "signal_eth_rt"} <= {x["name"] for x in sts}
    c.post("/api/live/paper/switch-all", headers=h, json={"paused": False})
    assert not any(x["paused"] for x in c.get("/api/paper").json()["strategies"])
    live_api._fails.clear()


def test_alert_buttons_from_wallet_coins(client, monkeypatch):
    from app import price_alerts as pa

    owner = "4242"
    mint = "4Di56UJzpnb7E4D7aLXFf7aLF5TrpJYv9Q3mR398pump"
    bot = TelegramAlerts(get_settings().model_copy(update={"telegram_bot_token": "123:test", "telegram_chat_id": owner}))
    calls = []

    async def fake_call(method, payload, timeout=None):
        calls.append((method, payload))
        return {"ok": True}

    async def held(session, settings, min_usd=1.0):
        return [{"mint": mint, "symbol": "PERRO", "price": 0.00002, "value": 120.0}]

    async def quotes(addresses, http=None):
        return {a: {"price": 0.00002, "symbol": "PERRO", "liq": 9600, "mcap": 20000, "h1": 0, "h24": 0, "url": ""}
                for a in addresses}

    monkeypatch.setattr(pa, "held_coins", held)
    monkeypatch.setattr(pa, "quotes", quotes)
    bot._call = fake_call
    msg = {"chat": {"id": int(owner)}, "message_id": 9}
    try:
        text, markup = client.portal.call(bot.alert_menu)
        btn = markup["inline_keyboard"][0][0]
        assert "PERRO" in btn["text"] and "$120" in btn["text"] and btn["callback_data"] == f"ac:{mint}"
        # the coin -> target buttons
        client.portal.call(bot.handle_callback, {"id": "c1", "data": btn["callback_data"], "message": msg})
        rows = calls[-1][1]["reply_markup"]["inline_keyboard"]
        datas = [b["callback_data"] for r in rows for b in r]
        assert f"ap:{mint}:+50%" in datas and f"ap:{mint}:-30%" in datas and f"at:{mint}" in datas
        assert all(len(d.encode()) <= 64 for d in datas)
        # a target button sets the alert
        client.portal.call(bot.handle_callback, {"id": "c2", "data": f"ap:{mint}:+50%", "message": msg})
        assert "$0.0000300" in calls[-1][1]["text"] and "+50%" in calls[-1][1]["text"]
        # typing a price after "✏️"
        client.portal.call(bot.handle_callback, {"id": "c3", "data": f"at:{mint}", "message": msg})
        assert client.portal.call(bot._typed_alert_target, owner, "0.00001")
        sent = calls[-1][1]["text"]
        assert "ينزل" in sent and "$0.0000100" in sent
        assert not client.portal.call(bot._typed_alert_target, owner, "hello")     # no longer waiting
        # someone else's tap is refused
        client.portal.call(bot.handle_callback, {"id": "c4", "data": f"ac:{mint}", "message": {"chat": {"id": 999}}})
        assert ("answerCallbackQuery", {"callback_query_id": "c4", "text": "Not allowed"}) in calls
    finally:
        client.portal.call(bot.close)


def test_live_eth_shows_the_ethereum_traders_trades(client, monkeypatch):
    from app.api import live as live_api
    from app.models import LivePosition

    s = get_settings()
    live_api._fails.clear()
    live_api._cache.clear()
    monkeypatch.setattr(s, "live_dashboard_password", "pw-eth")
    monkeypatch.setattr(s, "eth_trader_mode", "live")
    monkeypatch.setattr(live_api, "eth_address", lambda: "0xWALLET")

    async def values(positions):
        return {p["id"]: 50.0 for p in positions if p["symbol"] == "UP"}

    async def wallet(address):
        assert address == "0xWALLET"
        return {"eth": 0.1, "eth_usd": 2000.0}

    monkeypatch.setattr(live_api, "eth_sell_values", values)
    monkeypatch.setattr(live_api, "eth_wallet", wallet)

    async def decimals(tokens):
        return {tok.lower(): 0 for tok in tokens}
    monkeypatch.setattr(live_api, "eth_decimals", decimals)

    async def mk():
        async with SessionLocal() as ses:
            for sym, status, pnl, mode in [("UP", "open", None, "live"), ("NOQ", "open", None, "live"),
                                           ("WIN", "closed", 17.5, "live"), ("LOSS", "closed", -9.0, "live"),
                                           ("DRY", "closed", 100.0, "dry")]:
                ses.add(LivePosition(mode=mode, account="eth", token_address="0x" + sym, symbol=sym, leader_wallet="signal:eth",
                                     leader_trade_id=1, status=status, cost_usd=35.0, tokens_raw="1000", tokens_bought_raw="1000", pnl_usd=pnl,
                                     closed_at=live_api.datetime.now(live_api.timezone.utc) if status == "closed" else None))
            ses.add(LivePosition(mode="live", account="main", token_address="SOLX", symbol="SOLX", leader_wallet="L",
                                 leader_trade_id=1, status="closed", cost_usd=20.0, tokens_raw="0", pnl_usd=5.0))
            await ses.commit()

    c = client
    c.portal.call(mk)
    assert c.get("/api/live/eth").status_code == 401
    d = c.get("/api/live/eth", headers={"X-Live-Password": "pw-eth"}).json()
    assert d["mode"] == "live" and d["address"] == "0xWALLET" and d["trade_usd"] == s.eth_trade_usd
    assert {p["symbol"] for p in d["open"]} == {"UP", "NOQ"}
    assert {p["symbol"] for p in d["closed"]} == {"WIN", "LOSS"}          # not the dry run, not the Solana account
    up = next(p for p in d["open"] if p["symbol"] == "UP")
    noq = next(p for p in d["open"] if p["symbol"] == "NOQ")
    assert up["value_usd"] == 50.0 and abs(up["unrealized_usd"] - 15.0) < 1e-9 and abs(up["unrealized_pct"] - 300 / 7) < 1e-9
    assert noq["value_usd"] is None and noq["unrealized_usd"] is None    # no sell quote: shown as unknown
    # 1,000 tokens (0 decimals) for $35: $0.035 each; worth $50 now: $0.05; target +50%, stop as set
    assert abs(up["entry_price"] - 0.035) < 1e-12 and abs(up["price_now"] - 0.05) < 1e-12
    assert abs(up["tp_price"] - 0.035 * (1 + s.eth_tp_pct / 100)) < 1e-12 and up["sl_price"] < up["entry_price"]
    assert noq["price_now"] is None and noq["entry_price"] == 0.035
    assert d["open_cost_usd"] == 70.0 and d["open_value_usd"] == 50.0 and abs(d["unrealized_usd"] - 15.0) < 1e-9
    assert d["realized_usd"] == 8.5 and d["realized_24h"] == 8.5 and d["wins"] == 1 and d["win_rate"] == 0.5
    assert d["eth_balance"] == 0.1 and d["eth_balance_usd"] == 200.0
    monkeypatch.setattr(s, "eth_trader_mode", "dry")
    d = c.get("/api/live/eth", headers={"X-Live-Password": "pw-eth"}).json()
    assert d["address"] is None and [p["symbol"] for p in d["closed"]] == ["DRY"]
    live_api._fails.clear()
    live_api._cache.clear()


def test_live_eth_settings_from_the_dashboard(client, monkeypatch):
    from app.api import live as live_api

    s = get_settings()
    live_api._fails.clear()
    live_api._cache.clear()
    monkeypatch.setattr(s, "live_dashboard_password", "pw-set")
    monkeypatch.setattr(s, "eth_trader_mode", "dry")
    monkeypatch.setattr(s, "eth_trade_usd", 35.0)
    monkeypatch.setattr(s, "eth_tp_pct", 50.0)
    monkeypatch.setattr(s, "eth_sl_pct", -25.0)
    h = {"X-Live-Password": "pw-set"}
    c = client
    assert c.post("/api/live/eth/settings", json={"trade_usd": 60}).status_code == 401      # signed-in admin only
    r = c.post("/api/live/eth/settings", json={"trade_usd": 60, "max_open_usd": 300, "max_daily_loss_usd": 150,
                                                "sl_pct": -15}, headers=h)
    assert r.status_code == 200
    assert r.json()["chosen"] == {"trade_usd": 60.0, "max_open_usd": 300.0, "max_daily_loss_usd": 150.0, "sl_pct": -15.0}
    d = c.get("/api/live/eth", headers=h).json()
    assert d["trade_usd"] == 60.0 and d["sl_pct"] == -15.0 and d["tp_pct"] == 50.0           # TP left empty: default
    assert d["settings"]["defaults"]["trade_usd"] == 35.0 and "tp_pct" not in d["settings"]["chosen"]
    for bad in ({"sl_pct": 10}, {"tp_pct": 0}, {"trade_usd": 100, "max_open_usd": 50}, {"trade_usd": -5}):
        assert c.post("/api/live/eth/settings", json=bad, headers=h).status_code == 400, bad
    assert c.post("/api/live/eth/settings", json={"trade_usd": "lots"}, headers=h).status_code == 422
    assert c.post("/api/live/eth/settings", json={}, headers=h).json()["chosen"] == {}          # all back to defaults
    assert c.get("/api/live/eth", headers=h).json()["trade_usd"] == 35.0
    live_api._fails.clear()


def test_live_eth_coins_bought_by_hand(client, monkeypatch):
    """Coins the owner bought by hand on top of a bot trade: listed with their on-chain cost, then added to the trade
    (target and stop on the whole) or kept apart (the bot sells only its own amount)."""
    from sqlalchemy import select

    from app import eth_extras, eth_trader
    from app.api import live as live_api
    from app.models import LivePosition, TrackerCursor

    s = get_settings()
    live_api._fails.clear()
    live_api._cache.clear()
    monkeypatch.setattr(s, "live_dashboard_password", "pw-x")
    monkeypatch.setattr(s, "eth_trader_mode", "live")
    monkeypatch.setattr(live_api, "eth_address", lambda: "0xWALLET")
    held = {"0xA": 4000, "0xB": 1000}

    class Chain:
        def __init__(self, _s):
            self.http = self

        async def aclose(self):
            pass

        async def eth_usd(self):
            return 2000.0

        async def balance_of(self, token, owner):
            assert owner == "0xWALLET"
            return held.get(token, 0)                                     # other tests' trades: nothing extra

        async def decimals(self, token):
            return 2

        async def route(self, a, b, amount):
            return {"amountOutUsd": str(amount / 100), "gasUsd": "1"}

        async def rpc(self, method, params):
            q = params[0]
            if q["category"] == ["erc20"]:
                return {"transfers": [{"hash": "0xBOT"}, {"hash": "0xHAND"}]}
            if q["category"] == ["external"]:
                return {"transfers": [{"hash": "0xHAND", "value": 0.05}, {"hash": "0xBOT", "value": 0.0175},
                                      {"hash": "0xOTHER", "value": 1}]}
            if "fromAddress" in q:                                            # sent through a smart account
                return {"transfers": [{"hash": "0xHAND", "value": 0.01}]}
            return {"transfers": [{"hash": "0xHAND", "value": 0.004}]}           # ETH the router sent back

    monkeypatch.setattr(eth_trader, "EthChain", Chain)
    ids = {}

    async def mk():
        async with SessionLocal() as ses:
            for sym in ("A", "B"):
                p = LivePosition(mode="live", account="eth", token_address="0x" + sym, symbol=sym, leader_wallet="signal:eth",
                                 leader_trade_id=1, status="open", cost_usd=35.0, tokens_raw="1000",
                                 tokens_bought_raw="1000", buy_signature="0xBOT", fills=[])
                ses.add(p)
                await ses.flush()
                ids[sym] = p.id
            await ses.commit()

    c = client
    c.portal.call(mk)
    h = {"X-Live-Password": "pw-x"}
    assert c.get("/api/live/eth/extras").status_code == 401
    d = c.get("/api/live/eth/extras", headers=h).json()["extras"]
    assert len(d) == 1                                                              # B: the wallet holds only the bot's
    e = d[0]
    assert e["symbol"] == "A" and e["extra_raw"] == "3000" and e["extra_tokens"] == 30 and e["bot_tokens"] == 10
    assert abs(e["cost_estimate_usd"] - 112.0) < 1e-9 and e["txs"] == ["0xhand"] and e["value_usd"] == 29.0
    assert e["choice"] is None
    url = f"/api/live/eth/positions/{ids['A']}/extra"
    assert c.post(url, json={"action": "separate"}).status_code == 401              # signed-in admin only
    assert c.post(url, json={"action": "sell"}, headers=h).status_code == 400
    assert c.post(f"/api/live/eth/positions/{ids['B']}/extra", json={"action": "separate"}, headers=h).status_code == 409
    assert c.post(url, json={"action": "separate"}, headers=h).status_code == 200
    assert c.get("/api/live/eth/extras", headers=h).json()["extras"][0]["choice"] == "separate"
    assert c.post(url, json={"action": "adopt"}, headers=h).status_code == 400       # cost is needed
    r = c.post(url, json={"action": "adopt", "cost_usd": 112}, headers=h)
    assert r.status_code == 200 and r.json()["tokens_raw"] == "4000" and r.json()["cost_usd"] == 147.0
    assert c.get("/api/live/eth/extras", headers=h).json()["extras"] == []            # nothing extra any more

    async def check():
        async with SessionLocal() as ses:
            p = await ses.get(LivePosition, ids["A"])
            assert p.tokens_bought_raw == "4000" and p.fills[-1]["side"] == "buy_hand" and p.fills[-1]["txs"] == ["0xhand"]
            row = await ses.get(TrackerCursor, eth_extras.key(ids["A"]))
            assert '"adopted"' in row.value
            for sym in ("A", "B"):
                await ses.delete(await ses.get(LivePosition, ids[sym]))
            for k in (await ses.execute(select(TrackerCursor).where(TrackerCursor.key.like("eth:extra:%")))).scalars():
                await ses.delete(k)
            await ses.commit()

    c.portal.call(check)
    live_api._fails.clear()
    live_api._cache.clear()


def test_live_eth_a_trade_gets_its_own_target_and_stop(client, monkeypatch):
    from app.api import live as live_api
    from app.models import LivePosition

    s = get_settings()
    live_api._fails.clear()
    live_api._cache.clear()
    monkeypatch.setattr(s, "live_dashboard_password", "pw-tg")
    monkeypatch.setattr(s, "eth_trader_mode", "dry")
    monkeypatch.setattr(s, "eth_tp_pct", 50.0)
    monkeypatch.setattr(s, "eth_sl_pct", -35.0)

    async def values(positions):
        return {}

    async def decimals(tokens):
        return {t.lower(): 0 for t in tokens}

    monkeypatch.setattr(live_api, "eth_sell_values", values)
    monkeypatch.setattr(live_api, "eth_decimals", decimals)
    ids = {}

    async def mk():
        async with SessionLocal() as ses:
            for sym, status in (("TGT", "open"), ("SHUT", "closed")):
                p = LivePosition(mode="dry", account="eth", token_address="0x" + sym, symbol=sym, leader_wallet="signal:eth",
                                 leader_trade_id=1, status=status, cost_usd=40.0, tokens_raw="100",
                                 tokens_bought_raw="100")
                ses.add(p)
                await ses.flush()
                ids[sym] = p.id
            await ses.commit()

    c = client
    c.portal.call(mk)
    h = {"X-Live-Password": "pw-tg"}
    url = f"/api/live/eth/positions/{ids['TGT']}/targets"
    assert c.post(url, json={"tp_pct": 100}).status_code == 401                         # signed-in admin only
    assert c.post(url, json={"sl_pct": 60}, headers=h).status_code == 400               # stop above the +50% target
    assert c.post(f"/api/live/eth/positions/{ids['SHUT']}/targets", json={"tp_pct": 100}, headers=h).status_code == 404
    r = c.post(url, json={"tp_pct": 100, "sl_pct": -20}, headers=h)
    assert r.status_code == 200 and r.json()["tp_pct"] == 100 and r.json()["sl_pct"] == -20
    t = next(p for p in c.get("/api/live/eth", headers=h).json()["open"] if p["id"] == ids["TGT"])
    assert t["own_targets"] == {"tp_pct": 100.0, "sl_pct": -20.0}
    assert t["entry_price"] == 0.4 and abs(t["tp_price"] - 0.8) < 1e-9 and abs(t["sl_price"] - 0.32) < 1e-9
    assert c.post(url, json={}, headers=h).json()["own_targets"] == {}                  # back to the general ones
    t = next(p for p in c.get("/api/live/eth", headers=h).json()["open"] if p["id"] == ids["TGT"])
    assert t["tp_pct"] == 50 and t["sl_pct"] == -35 and t["own_targets"] == {}

    async def rm():
        async with SessionLocal() as ses:
            for i in ids.values():
                await ses.delete(await ses.get(LivePosition, i))
            await ses.commit()

    c.portal.call(rm)
    live_api._fails.clear()
    live_api._cache.clear()
