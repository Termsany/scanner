"""Price alerts and price lookups on Telegram (user's request 2026-11-30).

  /price <coin>               current price, market cap, liquidity, 1 h / 24 h change
  /alert <coin> <price>       alert when the price reaches it (above or below: decided from the price now)
  /alert <coin> +50% | -30%   alert at that move from the price now
  /alerts                     the open alerts;  /unalert <id>  removes one

<coin> is a token address (any chain DexScreener knows) or a symbol the bot has seen (our positions, tracked
wallets' trades, scanner tokens). Prices come from DexScreener (its deepest pair). Alerts are checked every
PRICE_ALERT_CHECK_S and fire once.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any

import httpx
from sqlalchemy import select

from app.models import LivePosition, PriceAlert, Token, WalletTrade

log = logging.getLogger(__name__)

DEX = "https://api.dexscreener.com/latest/dex/tokens/"
ADDR_RE = re.compile(r"^(0x[0-9a-fA-F]{40}|[1-9A-HJ-NP-Za-km-z]{32,44})$")
MAX_ALERTS = 50


def _now() -> datetime:
    return datetime.now(timezone.utc)


def fmt_price(p: float | None) -> str:
    if not p:
        return "?"
    if p >= 1:
        return f"${p:,.4f}"
    digits = max(2, -int(f"{p:e}".split("e")[1]) + 3)       # three significant digits
    return f"${p:.{min(digits, 14)}f}"


def fmt_usd(v: float | None) -> str:
    if v is None:
        return "?"
    a = abs(v)
    return f"${v / 1e9:.2f}B" if a >= 1e9 else f"${v / 1e6:.2f}M" if a >= 1e6 else f"${v / 1e3:.1f}k" if a >= 1e3 \
        else f"${v:,.0f}"


async def quotes(addresses: list[str], http: httpx.AsyncClient | None = None) -> dict[str, dict[str, Any]]:
    """{address: {price, symbol, mcap, liq, h1, h24, url}} from DexScreener's deepest pair, 30 addresses a call."""
    out: dict[str, dict[str, Any]] = {}
    own = http is None
    http = http or httpx.AsyncClient(timeout=15)
    try:
        # DexScreener caps the pairs per answer, so busy coins (USDC, PUMP) can crowd the others out of a
        # batch: the coins a batch missed are asked again one by one.
        parts = [addresses[i:i + 30] for i in range(0, len(addresses), 30)]
        retried = False
        while parts:
            part = parts.pop(0)
            try:
                pairs = ((await http.get(DEX + ",".join(part))).json() or {}).get("pairs") or []
            except Exception as exc:
                log.warning("price alerts: DexScreener failed: %s", exc)
                pairs = []
            for p in pairs:
                a = (p.get("baseToken") or {}).get("address")
                key = next((x for x in part if a and x.lower() == a.lower()), None)
                if not key:
                    continue
                liq = float((p.get("liquidity") or {}).get("usd") or 0)
                if key in out and out[key]["liq"] >= liq:
                    continue
                try:
                    price = float(p.get("priceUsd") or 0)
                except (TypeError, ValueError):
                    continue
                chg = p.get("priceChange") or {}
                out[key] = {"price": price, "symbol": (p.get("baseToken") or {}).get("symbol") or "", "liq": liq,
                            "mcap": p.get("marketCap") or p.get("fdv"), "h1": chg.get("h1"), "h24": chg.get("h24"),
                            "url": p.get("url") or "", "chain": p.get("chainId") or ""}
            if not parts and not retried:
                retried = True
                parts = [[a] for a in addresses if a not in out][:30]
    finally:
        if own:
            await http.aclose()
    return out


async def resolve(session, coin: str) -> str | None:
    """A token address from an address or a symbol the bot has seen (newest first)."""
    c = coin.strip().lstrip("$")
    if ADDR_RE.match(c):
        return c
    for q in (select(LivePosition.token_address).where(LivePosition.symbol.ilike(c)).order_by(LivePosition.id.desc()),
              select(WalletTrade.token_address).where(WalletTrade.symbol.ilike(c)).order_by(WalletTrade.id.desc()),
              select(Token.address).where(Token.symbol.ilike(c)).order_by(Token.id.desc())):
        hit = (await session.execute(q.limit(1))).scalar()
        if hit:
            return hit
    return None


def price_text(addr: str, q: dict[str, Any]) -> str:
    h1 = f"{q['h1']:+.1f}%" if isinstance(q.get("h1"), (int, float)) else "?"
    h24 = f"{q['h24']:+.1f}%" if isinstance(q.get("h24"), (int, float)) else "?"
    return (f"{q['symbol'] or addr[:6]}: {fmt_price(q['price'])}\n"
            f"market cap {fmt_usd(q.get('mcap'))} · liquidity {fmt_usd(q.get('liq'))} · 1h {h1} · 24h {h24}\n"
            f"{addr}\n{q.get('url') or ''}").strip()


async def price_command(session, coin: str) -> str:
    addr = await resolve(session, coin)
    if not addr:
        return f"ملقتش {coin}. ابعت عنوان العملة، أو اسمها زي ما بيظهر في الإشعارات."
    q = (await quotes([addr])).get(addr)
    if not q:
        return f"مفيش سعر لـ {coin} على DexScreener دلوقتي.\n{addr}"
    return price_text(addr, q)


def parse_target(arg: str, now_price: float) -> tuple[float, str] | None:
    """'0.00002', '$0.00002', '+50%', '-30%', '2x' -> (target price, 'above' | 'below')."""
    a = arg.strip().replace(",", "").lstrip("$")
    try:
        if a.endswith("%"):
            target = now_price * (1 + float(a[:-1]) / 100)
        elif a.lower().endswith("x"):
            target = now_price * float(a[:-1])
        else:
            target = float(a)
    except ValueError:
        return None
    if target <= 0 or target == now_price:
        return None
    return target, ("above" if target > now_price else "below")


async def alert_command(session, chat_id: str, args: list[str]) -> str:
    if len(args) < 2:
        return "اكتب: /alert <العملة> <السعر>  مثلاً /alert PERRO 0.00002 أو /alert PERRO +50% أو /alert PERRO -30%"
    addr = await resolve(session, args[0])
    if not addr:
        return f"ملقتش {args[0]}. ابعت عنوان العملة."
    q = (await quotes([addr])).get(addr)
    if not q or not q["price"]:
        return f"مفيش سعر لـ {args[0]} دلوقتي، فمقدرش أحط تنبيه."
    t = parse_target(args[1], q["price"])
    if not t:
        return "السعر مش مفهوم. اكتب رقم (0.00002) أو نسبة (+50% / -30%) أو مضاعف (2x)."
    open_n = len((await session.execute(select(PriceAlert.id).where(PriceAlert.chat_id == str(chat_id),
                                                                     PriceAlert.active.is_(True)))).all())
    if open_n >= MAX_ALERTS:
        return f"عندك {open_n} تنبيه مفتوح، ده الحد. امسح واحد بـ /unalert."
    a = PriceAlert(chat_id=str(chat_id), token_address=addr, symbol=(q["symbol"] or "")[:64], direction=t[1],
                   target_usd=t[0], price_at_set=q["price"], active=True)
    session.add(a)
    await session.commit()
    arrow = "يطلع لـ" if t[1] == "above" else "ينزل لـ"
    return (f"⏰ تنبيه #{a.id}: {a.symbol or addr[:6]} لما {arrow} {fmt_price(t[0])} "
            f"(دلوقتي {fmt_price(q['price'])}، {(t[0] / q['price'] - 1) * 100:+.0f}%)")


async def list_command(session, chat_id: str) -> str:
    rows = (await session.execute(select(PriceAlert).where(PriceAlert.chat_id == str(chat_id),
                                                           PriceAlert.active.is_(True))
                                  .order_by(PriceAlert.id))).scalars().all()
    if not rows:
        return "مفيش تنبيهات مفتوحة. حط واحد بـ /alert <العملة> <السعر>."
    now = await quotes(sorted({r.token_address for r in rows}))
    lines = ["التنبيهات المفتوحة:"]
    for r in rows:
        p = (now.get(r.token_address) or {}).get("price")
        gap = f" (فاضل {(r.target_usd / p - 1) * 100:+.0f}%)" if p else ""
        lines.append(f"#{r.id} {r.symbol or r.token_address[:6]} {'≥' if r.direction == 'above' else '≤'} "
                     f"{fmt_price(r.target_usd)} · دلوقتي {fmt_price(p)}{gap}")
    lines.append("امسح بـ /unalert <الرقم>")
    return "\n".join(lines)


async def unalert_command(session, chat_id: str, args: list[str]) -> str:
    if not args or not args[0].lstrip("#").isdigit():
        return "اكتب: /unalert <رقم التنبيه> (شوف الأرقام بـ /alerts)"
    a = await session.get(PriceAlert, int(args[0].lstrip("#")))
    if a is None or a.chat_id != str(chat_id) or not a.active:
        return "مفيش تنبيه مفتوح بالرقم ده."
    a.active = False
    await session.commit()
    return f"اتمسح تنبيه #{a.id} ({a.symbol})."


async def check_alerts(session, send) -> int:
    """Fire every open alert whose target the price has reached; returns how many fired. `send(chat_id, text)`."""
    rows = (await session.execute(select(PriceAlert).where(PriceAlert.active.is_(True)))).scalars().all()
    if not rows:
        return 0
    now = await quotes(sorted({r.token_address for r in rows}))
    fired = 0
    for r in rows:
        q = now.get(r.token_address)
        if not q or not q["price"]:
            continue
        p = q["price"]
        if (r.direction == "above" and p >= r.target_usd) or (r.direction == "below" and p <= r.target_usd):
            r.active, r.triggered_at, r.triggered_price = False, _now(), p
            await session.commit()
            icon = "🚀" if r.direction == "above" else "🔻"
            await send(r.chat_id, f"{icon} تنبيه #{r.id}: {r.symbol or r.token_address[:6]} وصل {fmt_price(p)} "
                                  f"(هدفك {fmt_price(r.target_usd)}، {(p / r.price_at_set - 1) * 100:+.0f}% من وقت "
                                  f"ما حطيته)\n{price_text(r.token_address, q)}")
            fired += 1
    return fired


TARGETS = ("+25%", "+50%", "2x", "3x", "-20%", "-30%", "-50%")


async def held_coins(session, settings, min_usd: float = 1.0) -> list[dict[str, Any]]:
    """The coins in the trading wallets now (every account), worth >= min_usd: [{mint, symbol, price, value}]."""
    from app.api.live import wallet_holdings
    from app.live import SOL_MINT, STABLES, live_status

    st = await live_status(session, settings)
    amounts: dict[str, float] = {}
    async with httpx.AsyncClient(timeout=15) as http:
        for a in st.get("accounts") or []:
            pk = a.get("pubkey")
            if not pk:
                continue
            try:
                held = await wallet_holdings(http, pk)
            except Exception as exc:
                log.warning("price alerts: wallet balances failed: %s", exc)
                continue
            for m, h in held.items():
                if m in STABLES or m == SOL_MINT:
                    continue
                amounts[m] = amounts.get(m, 0.0) + h["raw"] / 10 ** h["decimals"]
        q = await quotes(sorted(amounts), http) if amounts else {}
    out = []
    for m, amt in amounts.items():
        p = (q.get(m) or {}).get("price")
        if p and amt * p >= min_usd:
            out.append({"mint": m, "symbol": q[m]["symbol"] or m[:6], "price": p, "value": amt * p})
    out.sort(key=lambda c: -c["value"])
    return out
