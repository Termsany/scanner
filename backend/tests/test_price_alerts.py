"""Telegram price alerts and price lookups (app/price_alerts.py)."""

from datetime import datetime, timezone

import httpx
import respx

from app import price_alerts as pa
from app.models import Chain, PriceAlert, WalletTrade
from tests.test_live import LEADER, _db

MINT = "4Di56UJzpnb7E4D7aLXFf7aLF5TrpJYv9Q3mR398pump"
PRICE = {"v": 0.00002}


def dex(req):
    return httpx.Response(200, json={"pairs": [
        {"baseToken": {"address": MINT, "symbol": "PERRO"}, "priceUsd": str(PRICE["v"]), "liquidity": {"usd": 9600},
         "marketCap": 20000, "priceChange": {"h1": -3.2, "h24": -42.7}, "url": "https://dexscreener.com/solana/x"},
        {"baseToken": {"address": MINT, "symbol": "PERRO"}, "priceUsd": "0.5", "liquidity": {"usd": 10}}]})


def test_targets():
    assert pa.parse_target("+50%", 1.0) == (1.5, "above")
    assert pa.parse_target("-30%", 1.0) == (0.7, "below")
    assert pa.parse_target("2x", 1.0) == (2.0, "above")
    assert pa.parse_target("$0.5", 1.0) == (0.5, "below")
    assert pa.parse_target("abc", 1.0) is None and pa.parse_target("1", 1.0) is None
    assert pa.fmt_price(0.0000159512) == "$0.00001595" and pa.fmt_price(1234.5) == "$1,234.5000"


def test_alert_by_symbol_fires_once_when_crossed():
    PRICE["v"] = 0.00002
    sent = []

    async def send(chat, text):
        sent.append((chat, text))

    async def body(sess):
        sess.add(WalletTrade(chain=Chain.solana, wallet=LEADER, tx_hash="t1", token_address=MINT, symbol="PERRO",
                             side="buy", block_time=datetime.now(timezone.utc)))
        await sess.commit()
        with respx.mock:
            respx.get(url__startswith=pa.DEX).mock(side_effect=dex)
            price = await pa.price_command(sess, "perro")
            msg = await pa.alert_command(sess, "42", ["PERRO", "+50%"])
            listed = await pa.list_command(sess, "42")
            none = await pa.check_alerts(sess, send)              # not there yet
            PRICE["v"] = 0.000031
            fired = await pa.check_alerts(sess, send)
            again = await pa.check_alerts(sess, send)             # fires once
        a = (await sess.get(PriceAlert, 1))
        return price, msg, listed, none, fired, again, a

    price, msg, listed, none, fired, again, a = _db(body)
    assert "PERRO: $0.0000200" in price and "liquidity $9.6k" in price and "24h -42.7%" in price
    assert "#1" in msg and "$0.0000300" in msg and a.direction == "above"
    assert "#1 PERRO ≥ $0.0000300" in listed
    assert (none, fired, again) == (0, 1, 0) and not a.active and a.triggered_price == 0.000031
    assert sent and sent[0][0] == "42" and "🚀" in sent[0][1]


def test_unalert_and_unknown_coin():
    async def body(sess):
        sess.add(PriceAlert(chat_id="42", token_address=MINT, symbol="PERRO", direction="below", target_usd=1.0,
                            price_at_set=2.0, active=True))
        await sess.commit()
        wrong = await pa.unalert_command(sess, "7", ["1"])          # someone else's alert
        ok = await pa.unalert_command(sess, "42", ["#1"])
        unknown = await pa.price_command(sess, "NOPE")
        return wrong, ok, unknown

    wrong, ok, unknown = _db(body)
    assert "مفيش تنبيه" in wrong and "اتمسح" in ok and "ملقتش" in unknown


def test_quotes_asks_again_for_coins_a_batch_missed():
    other = "FsFqQGxCLemonLemonLemonLemonLemonLemonpump1"
    asked = []

    def answer(req):
        part = str(req.url).split("/tokens/")[1].split(",")
        asked.append(part)
        if len(part) > 1:          # the batch answer is full of MINT's pairs only
            return dex(req)
        return httpx.Response(200, json={"pairs": [{"baseToken": {"address": other, "symbol": "Lemon"},
                                                    "priceUsd": "0.000016", "liquidity": {"usd": 5000}}]})

    async def go():
        with respx.mock:
            respx.get(url__startswith=pa.DEX).mock(side_effect=answer)
            return await pa.quotes([MINT, other])

    import asyncio
    q = asyncio.run(go())
    assert q[other]["price"] == 0.000016 and q[MINT]["symbol"] == "PERRO" and asked[1] == [other]
