"""Ethereum signal trader: the signal_eth_rt paper rule, as a dry run or for real money (user's request 2026-11-29).

ETH_TRADER_MODE: off (default) | dry | live.

Entries: a new scanner signal on Ethereum with score >= ETH_MIN_SCORE, not a honeypot, buy + sell tax under
ETH_MAX_TAX_PCT, no open position in the coin, the account's open budget and 24 h loss limit respected, and a
buy-and-sell-back quote (app/eth_quotes) losing at most ETH_MAX_ROUNDTRIP_PCT. Exits, checked every
ETH_CHECK_SECONDS on a real sell quote: +ETH_TP_PCT, ETH_SL_PCT (two readings in a row), or after ETH_MAX_HOLD_MINUTES;
a crash quote is first checked against a small probe sale (a broken route is not a crash).

Swaps go through KyberSwap's aggregator (no key). dry: the quote is the trade, nothing is signed. live: an EIP-1559
transaction signed with ETH_PRIVATE_KEY, sent through ETH_SEND_URL (Flashbots Protect by default, so sandwich bots
can't see it in the public mempool), confirmed on ETH_RPC_URL; the router is approved for the token before a sell.
One trade at a time. Positions are LivePosition rows of account "eth".
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import func, select

from app import eth_targets
from app.config import Settings, get_settings
from app.models import Chain, LivePosition, Signal, Token, TrackerCursor

log = logging.getLogger("eth")

ACCOUNT = "eth"
LEADER = "signal:eth"
CURSOR = "eth:signals"
NATIVE = "0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE"
KYBER = "https://aggregator-api.kyberswap.com/ethereum/api/v1"
MAX_UINT = 2 ** 256 - 1
RECEIPT_WAIT_S = 180.0
RELAY_WAIT_S = 420.0
PENDING_GIVE_UP_S = 900.0   # a sent buy with no receipt this long is dropped (Flashbots gives up after ~5 min)    # Flashbots keeps a private transaction for 25 blocks (~5 min): wait for its verdict, not less
PROTECT_STATUS = "https://protect.flashbots.net/tx"
SEND_TRIES = 2          # per relay
SEND_RETRY_S = 1.0


CRASH_PCT = -80.0       # a stop reading this deep is checked against a small probe sale first
BROKEN_RATIO = 3.0      # ... and ignored if the probe gets over 3x as much per token
DEX = "https://api.dexscreener.com/tokens/v1/ethereum"
GUARD_MIN_LIQ_X = 2.0   # the market price is trusted only from a pool holding at least this many times our stake


class EthError(Exception):
    pass


class WouldRevert(EthError):
    """The swap fails when simulated on the latest block: nothing was signed or sent."""


def _now():
    from app.live import _now as now

    return now()


def _word(addr: str) -> str:
    return addr.lower().replace("0x", "").rjust(64, "0")


class EthChain:
    """KyberSwap quotes and swap building, and the Ethereum JSON-RPC calls the trader needs."""

    def __init__(self, s: Settings, http: httpx.AsyncClient | None = None) -> None:
        self.s = s
        self.http = http or httpx.AsyncClient(timeout=20, headers={"x-client-id": "alpha-scanner"})
        self._ids = 0

    async def route(self, token_in: str, token_out: str, amount: int) -> dict[str, Any] | None:
        for attempt in range(3):
            r = await self.http.get(f"{KYBER}/routes", params={"tokenIn": token_in, "tokenOut": token_out,
                                                               "amountIn": str(amount)})
            if r.status_code in (403, 429):                  # their rate limit
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            d = r.json() if r.status_code == 200 else {}
            return (d.get("data") or {}).get("routeSummary")
        return None

    async def build(self, summary: dict[str, Any], who: str) -> dict[str, Any]:
        body = {"routeSummary": summary, "sender": who, "recipient": who,
                "slippageTolerance": self.s.eth_slippage_bps, "deadline": int(time.time()) + 1200}
        r = await self.http.post(f"{KYBER}/route/build", json=body)
        d = (r.json() if r.status_code == 200 else {}).get("data")
        if not d or not d.get("data") or not d.get("routerAddress"):
            raise EthError(f"KyberSwap build failed: HTTP {r.status_code} {r.text[:200]}")
        return d

    async def rpc(self, method: str, params: list[Any], url: str | None = None) -> Any:
        self._ids += 1
        r = await self.http.post(url or self.s.eth_rpc_url,
                                 json={"jsonrpc": "2.0", "id": self._ids, "method": method, "params": params})
        body = r.json()
        if body.get("error"):
            raise EthError(f"{method}: {str(body['error'])[:200]}")
        return body.get("result")

    async def eth_usd(self) -> float:
        probe = await self.route(NATIVE, "0xdAC17F958D2ee523a2206206994597C13D831ec7", 10 ** 16)
        px = float(probe["amountInUsd"]) * 100 if probe else 0.0
        from app.risk import finite

        if not finite(px) or px <= 0:
            raise EthError("no ETH price")
        if not self.s.eth_usd_sane_min <= px <= self.s.eth_usd_sane_max:
            # 2026-12 audit: one bad quote here sized the buy (wei = usd / price), so a tiny price meant a huge buy
            raise EthError(f"ETH price ${px:,.2f} outside the sane range: quote not trusted")
        return px

    async def market(self, token: str) -> tuple[float, float] | None:
        """(USD price, pool liquidity in USD) of the token's deepest DexScreener pool, or None."""
        r = await self.http.get(f"{DEX}/{token}", timeout=8)
        pairs = r.json() if r.status_code == 200 else []
        best = None
        for pair in pairs if isinstance(pairs, list) else []:
            if str((pair.get("baseToken") or {}).get("address", "")).lower() != token.lower():
                continue
            px, liq = float(pair.get("priceUsd") or 0), float((pair.get("liquidity") or {}).get("usd") or 0)
            if px > 0 and (best is None or liq > best[1]):
                best = (px, liq)
        return best

    async def decimals(self, token: str) -> int:
        if not hasattr(self, "_dec"):
            self._dec: dict[str, int] = {}
        key = token.lower()
        if key not in self._dec:
            self._dec[key] = int(await self.rpc("eth_call", [{"to": token, "data": "0x313ce567"}, "latest"]), 16)
        return self._dec[key]

    async def balance_of(self, token: str, owner: str) -> int:
        out = await self.rpc("eth_call", [{"to": token, "data": "0x70a08231" + _word(owner)}, "latest"])
        return int(out or "0x0", 16)

    async def allowance(self, token: str, owner: str, spender: str) -> int:
        out = await self.rpc("eth_call", [{"to": token, "data": "0xdd62ed3e" + _word(owner) + _word(spender)},
                                          "latest"])
        return int(out or "0x0", 16)


class EthSignalTrader:
    def __init__(self, settings: Settings | None = None, session_factory=None, chain: EthChain | None = None,
                 notify=None) -> None:
        self.s = settings or get_settings()
        self.base = self.s                       # the .env; self.s = it with the owner's dashboard choices on top
        if session_factory is None:
            from app.db import SessionLocal

            session_factory = SessionLocal
        self.Session = session_factory
        self.chain = chain or EthChain(self.s)
        self.notify = notify or self._telegram
        self.mode = (self.s.eth_trader_mode or "off").lower()
        self.acct = None
        if self.mode == "live":
            try:
                from eth_account import Account

                if not self.s.eth_private_key or not self.s.eth_rpc_url:
                    raise EthError("ETH_TRADER_MODE=live needs ETH_PRIVATE_KEY and ETH_RPC_URL")
                self.acct = Account.from_key(self.s.eth_private_key.strip())
            except Exception as exc:                  # never take the worker down: stay off and say why
                log.error("Ethereum signal trader off: %s", str(exc)[:200])
                self.mode = "off"
        elif self.mode == "dry" and not self.s.eth_rpc_url:
            pass                                      # dry runs need only KyberSwap
        self._seen: dict[int, int] = {}          # position id -> readings in a row past the target / stop
        self._held: dict[int, Any] = {}          # position id -> when the sell-quote guard first held its sale
        self._released: set[int] = set()         # ... and those it has let go after ETH_GUARD_MAX_MINUTES
        self._gone: dict[int, int] = {}          # position id -> readings in a row with the coin gone from the wallet

    @property
    def address(self) -> str | None:
        return self.acct.address if self.acct else None

    async def _telegram(self, text: str) -> None:
        from app.live import LiveTrader

        await LiveTrader(self.s)._telegram(text)

    def _tx(self, h: str) -> str:
        return "(simulated, nothing sent)" if h.startswith("dry-") else f"https://etherscan.io/tx/{h}"

    # ---- the loop -------------------------------------------------------------------------------------------
    async def run_forever(self) -> None:
        if self.mode not in ("dry", "live"):
            return
        log.info("Ethereum signal trader started: %s, $%.0f a trade%s", self.mode, self.s.eth_trade_usd,
                 f", wallet {self.address}" if self.address else "")
        from app.live import hold_lease, lease_holder_id

        holder = lease_holder_id()
        while True:
            try:
                async with self.Session() as session:
                    leased = await hold_lease(session, "eth-trader", holder)
                if leased:
                    await self.step()
                else:
                    log.warning("eth trader: another worker holds the trading lease; waiting")
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("eth trader step failed")
            await asyncio.sleep(self.s.eth_check_seconds)

    async def step(self) -> None:
        async with self.Session() as session:
            await self.load_settings(session)
            await self.reconcile(session)
            await self.entries(session)
            await self.exits(session)
            await self.beat(session)
        await self.maybe_report()

    async def reconcile(self, session) -> int:
        """Finish buys left "pending" (sent, then the worker stopped before the receipt): mined -> open with the coins
        the wallet holds, so exits manage them; reverted, or not mined after PENDING_GIVE_UP_S -> failed."""
        if self.mode != "live":
            return 0
        rows = (await session.execute(select(LivePosition).where(
            LivePosition.account == ACCOUNT, LivePosition.mode == self.mode,
            LivePosition.status == "pending"))).scalars().all()
        done = 0
        for p in rows:
            try:
                rec = await self.chain.rpc("eth_getTransactionReceipt", [p.buy_signature])
                if rec and int(rec.get("status") or "0x0", 16) == 1:
                    tokens = await self.chain.balance_of(p.token_address, self.address)
                    if tokens <= 0:
                        p.status, p.error = "failed", "mined, but the wallet holds none of the coin"
                    else:
                        p.status, p.tokens_raw, p.tokens_bought_raw = "open", str(tokens), str(tokens)
                        p.fills = [{**(p.fills or [{}])[0], "tokens_raw": str(tokens), "reconciled": True}]
                        await self.notify(f"[eth] ✅ Bought ${p.symbol} (recorded after a restart) for "
                                          f"${p.cost_usd:,.2f}\n{p.token_address}\n{self._tx(p.buy_signature)}")
                elif rec:
                    p.status, p.error = "failed", f"transaction {p.buy_signature} reverted"
                elif (_now() - _utc(p.opened_at)).total_seconds() > PENDING_GIVE_UP_S:
                    p.status, p.error = "failed", f"transaction {p.buy_signature} never mined"
                else:
                    continue
                await session.commit()
                done += 1
                log.info("eth: pending buy %s -> %s", p.symbol, p.status)
            except Exception:
                log.warning("eth: reconcile %s failed", p.symbol, exc_info=True)
        return done

    async def load_settings(self, session) -> None:
        """Size, limits, target and stop as the owner set them on the dashboard (app/eth_settings.py), else the .env."""
        from app import eth_settings

        try:
            chosen = await eth_settings.stored(session)
        except Exception:
            log.warning("eth: settings unreadable; keeping the last ones", exc_info=True)
            return
        new = eth_settings.effective(self.base, chosen)
        if any(getattr(new, n) != getattr(self.s, n) for n, _, _ in eth_settings.FIELDS.values()):
            log.info("eth: settings now $%.2f a trade, $%.0f open, $%.0f daily loss, +%g%% / %g%%", new.eth_trade_usd,
                     new.eth_max_open_usd, new.eth_max_daily_loss_usd, new.eth_tp_pct, new.eth_sl_pct)
        self.s = new

    async def beat(self, session) -> None:
        """Heartbeat for deploy/monitor/watchdog.py (2026-12-03..08 the trader stood still for days unnoticed), and the
        wallet it trades from (only the public address), so the watchdog can check its ETH."""
        from app.live import HEARTBEAT, PUBKEY, _key, _put

        await _put(session, _key(HEARTBEAT, ACCOUNT), _now().isoformat())
        if self.address:
            await _put(session, _key(PUBKEY, ACCOUNT), self.address)
        await session.commit()

    async def maybe_report(self) -> bool:
        """Once a day, from ETH_REPORT_HOUR_UTC on: the live-vs-paper report (app/eth_report.py) on Telegram."""
        if not self.s.eth_report_enabled:
            return False
        now = _now()
        if now.hour < self.s.eth_report_hour_utc:
            return False
        from app import eth_report

        today = now.date().isoformat()
        async with self.Session() as session:
            row = await session.get(TrackerCursor, eth_report.CURSOR)
            if row is not None and row.value >= today:
                return False
            if row is None:
                session.add(TrackerCursor(key=eth_report.CURSOR, value=today))
            else:
                row.value = today
            await session.commit()                 # at most once a day, even if sending fails
            text = await eth_report.daily_report(session, self.mode, now)
        await self.notify(text)
        return True

    # ---- entries --------------------------------------------------------------------------------------------
    async def _cursor(self, session, current: int) -> int | None:
        row = await session.get(TrackerCursor, CURSOR)
        if row is None:
            session.add(TrackerCursor(key=CURSOR, value=str(current)))
            await session.commit()
            return None                            # first run: trade new signals only
        return int(row.value)

    async def entries(self, session) -> int:
        top = (await session.execute(select(func.max(Signal.id)))).scalar() or 0
        since = await self._cursor(session, top)
        if since is None or top <= since:
            return 0
        rows = (await session.execute(select(Signal, Token).join(Token, Token.id == Signal.token_id)
                                      .where(Signal.id > since).order_by(Signal.id))).all()
        bought = 0
        for sig, tok in rows:
            # cursor first (at most once): a restart in the middle of a swap never buys the same signal twice
            row = await session.get(TrackerCursor, CURSOR)
            row.value = str(sig.id)
            await session.commit()
            chain = tok.chain.value if isinstance(tok.chain, Chain) else str(tok.chain)
            if chain == "ethereum" and sig.score >= self.s.eth_min_score:
                why = await self.skip_reason(session, tok)
                if why:
                    log.info("eth: skip %s (%s)", tok.symbol, why)
                else:
                    try:
                        if await self.buy(session, tok, sig):
                            bought += 1
                    except Exception as exc:
                        log.warning("eth: buy %s failed: %s", tok.symbol, exc)
                        await self.notify(f"[eth] ❌ Buy ${tok.symbol} failed: {str(exc)[:200]}\n{tok.address}")
        return bought

    async def skip_reason(self, session, tok: Token) -> str | None:
        from app.live import is_paused, realized_24h

        if await is_paused(session):
            return "paused (/live on to resume)"
        if tok.is_honeypot:
            return "honeypot"
        if tok.is_honeypot is None and self.s.eth_require_known_security:
            return "no honeypot verdict (security data missing)"
        tax = (tok.buy_tax or 0.0) + (tok.sell_tax or 0.0)
        if tax > self.s.eth_max_tax_pct:
            return f"tax {tax:.1f}%"
        mine = [LivePosition.account == ACCOUNT, LivePosition.mode == self.mode]
        if (await session.execute(select(LivePosition.id).where(
                LivePosition.token_address == tok.address, LivePosition.status.in_(("open", "pending")),
                *mine))).first():
            return "already holding"
        open_cost = (await session.execute(select(func.sum(LivePosition.cost_usd)).where(
            LivePosition.status.in_(("open", "pending")), *mine))).scalar() or 0.0
        if open_cost + self.s.eth_trade_usd > self.s.eth_max_open_usd + 1e-6:
            return f"limit: ${open_cost:,.0f} open"
        loss = await realized_24h(session, self.mode, ACCOUNT)
        if loss <= -self.s.eth_max_daily_loss_usd:
            return f"daily loss limit (${loss:,.2f})"
        why = await self._can_take_coins(session, tok) if self.s.eth_skip_takeable else None
        if why:
            return why
        from app import eth_quotes

        rt = await eth_quotes.roundtrip_loss_pct(tok.address, self.s.eth_trade_usd)
        if rt is None or rt > self.s.eth_max_roundtrip_pct:
            return f"round trip {rt}%"
        return None

    async def buy(self, session, tok: Token, sig: Signal) -> bool:
        from app.risk import check_buy

        check_buy(self.s.eth_trade_usd, None, self.s.eth_slippage_bps, self.s)
        eth_usd = await self.chain.eth_usd()
        wei = int(self.s.eth_trade_usd / eth_usd * 1e18)
        q = await self.chain.route(NATIVE, tok.address, wei)
        if not q or int(q.get("amountOut") or 0) <= 0:
            raise EthError("no buy route")
        def record(h: str, quote: dict[str, Any], tokens: int, status: str) -> LivePosition:
            gas_usd = float(quote.get("gasUsd") or 0)
            cost = float(quote.get("amountInUsd") or self.s.eth_trade_usd) + gas_usd
            return LivePosition(mode=self.mode, account=ACCOUNT, token_address=tok.address,
                                symbol=(tok.symbol or "")[:60], leader_wallet=LEADER, leader_trade_id=sig.id,
                                status=status, cost_usd=cost, sol_spent=wei / 1e18, tokens_raw=str(tokens),
                                tokens_bought_raw=str(tokens), buy_signature=h,
                                fills=[{"side": "buy", "sig": h, "eth": wei / 1e18, "usd": round(cost, 2),
                                        "quoted_tokens": quote["amountOut"], "tokens_raw": str(tokens),
                                        "gas_usd": round(gas_usd, 4), "score": sig.score, "at": _now().isoformat()}])

        if self.mode == "dry":
            pos = record(f"dry-{int(time.time() * 1000)}", q, int(q["amountOut"]), "open")
            session.add(pos)
        else:
            before = await self.chain.balance_of(tok.address, self.address)
            pending: list[LivePosition] = []

            async def sent(h: str) -> None:
                # 2026-12-12 BATON: a restart while waiting for the receipt lost a bought coin (sent, never recorded).
                # The row exists from the moment the transaction does; reconcile() finishes it after a restart.
                pending.append(record(h, q, 0, "pending"))
                session.add(pending[0])
                await session.commit()

            try:
                h = await self.send_swap(q, value_wei=wei, on_sent=sent)
            except WouldRevert as exc:                 # 2026-12-12 ASTERINU: a route that went stale before the send
                log.warning("eth: buy %s would revert (%s): new route, one more try", tok.symbol, str(exc)[:120])
                await asyncio.sleep(2)
                q = await self.chain.route(NATIVE, tok.address, wei)
                if not q or int(q.get("amountOut") or 0) <= 0:
                    raise EthError("no buy route") from exc
                h = await self.send_swap(q, value_wei=wei, on_sent=sent)
            except EthError as exc:
                if pending and "reverted" in str(exc):
                    pending[0].status, pending[0].error = "failed", str(exc)[:300]
                    await session.commit()
                raise                                  # not confirmed yet: the row stays pending for reconcile()
            tokens = await self.chain.balance_of(tok.address, self.address) - before
            pos = pending[0] if pending else record(h, q, 0, "pending")
            if tokens <= 0:
                pos.status, pos.error = "failed", f"buy {h} returned no tokens"
                await session.commit()
                raise EthError(f"buy {h} returned no tokens")
            pos.status, pos.tokens_raw, pos.tokens_bought_raw = "open", str(tokens), str(tokens)
            pos.fills = [{**(pos.fills or [{}])[0], "tokens_raw": str(tokens)}]
            if not pending:
                session.add(pos)
        h, cost = pos.buy_signature, pos.cost_usd
        await session.commit()
        log.info("eth: BUY %s for $%.2f (%s)", tok.symbol, cost, h)
        await self.notify(f"[eth{' dry' if self.mode == 'dry' else ''}] ✅ Bought ${tok.symbol} for ${cost:,.2f} "
                          f"(score {sig.score})\nSell at +{self.s.eth_tp_pct:g}% / {self.s.eth_sl_pct:g}% / "
                          f"{self.s.eth_max_hold_minutes / 60:g} h\n{tok.address}\n"
                          f"https://dexscreener.com/ethereum/{tok.address}\n{self._tx(h)}")
        return True

    # ---- exits ----------------------------------------------------------------------------------------------
    async def exits(self, session) -> int:
        rows = (await session.execute(select(LivePosition).where(
            LivePosition.account == ACCOUNT, LivePosition.mode == self.mode,
            LivePosition.status == "open"))).scalars().all()
        sold = 0
        own = await eth_targets.stored(session) if rows else {}   # a trade's own target / stop, set on the dashboard
        for p in rows:
            tp, sl = eth_targets.levels(p.id, own, self.s.eth_tp_pct, self.s.eth_sl_pct)
            # 2026-12-12 ASTERINU: sold by hand while short of target and stop, so the check at sale time never ran
            # and the trade sat "open" with an empty wallet: the balance is checked on every pass
            if self.mode == "live" and await self._sold_elsewhere(session, p):
                continue
            age = _now() - _utc(p.opened_at)
            q = await self.chain.route(p.token_address, NATIVE, int(p.tokens_raw))
            if q is None:
                if age >= timedelta(minutes=self.s.eth_max_hold_minutes):
                    log.warning("eth: %s past max hold but no sell route", p.symbol)
                continue
            value = float(q.get("amountOutUsd") or 0) - float(q.get("gasUsd") or 0)
            pct = ((value + (p.proceeds_usd or 0)) / p.cost_usd - 1) * 100 if p.cost_usd else 0.0
            reason, far = None, False
            if pct >= tp:
                reason, far = "take_profit", pct >= tp * 1.5
            elif pct <= sl:
                reason = "stop_loss"                      # never on one reading (two in a row)
            elif age >= timedelta(minutes=self.s.eth_max_hold_minutes):
                reason, far = "max_hold", True
            if reason is None:
                self._seen.pop(p.id, None)
                self._held.pop(p.id, None)
                self._released.discard(p.id)
                continue
            if reason != "take_profit" and await self._quote_guard(p, value):
                self._seen.pop(p.id, None)
                continue
            # 2026-11-30 one KyberSwap quote priced Fortnite2 ($332k liquidity, up on the day) at $0.17 for $50 of it,
            # and the dry run sold: a crash quote is checked against a small probe sale before it can sell anything
            if pct <= CRASH_PCT and await self._broken_route(p, q):
                log.warning("eth: %s quote %.0f%% looks like a broken route (a small sell prices it far higher): "
                            "not selling on it", p.symbol, pct)
                self._seen.pop(p.id, None)
                continue
            self._seen[p.id] = self._seen.get(p.id, 0) + 1
            if self._seen[p.id] < 2 and not far:
                continue                                   # two readings in a row, unless far past
            self._seen.pop(p.id, None)
            try:
                await self.sell(session, p, q, reason)
                sold += 1
            except Exception as exc:
                log.warning("eth: sell %s failed: %s", p.symbol, exc)
                again = p.error == str(exc)[:300]
                p.error = str(exc)[:300]
                await session.commit()
                if not again:                              # once per new error, not every ETH_CHECK_SECONDS
                    await self.notify(f"[eth] ❌ Sell ${p.symbol} failed: {str(exc)[:200]}\n{p.token_address}\n"
                                      f"Retrying every {self.s.eth_check_seconds:g} s; no new message unless the "
                                      f"error changes")
        return sold

    async def _sold_elsewhere(self, session, p: LivePosition) -> bool:
        """The wallet no longer holds the coin: the owner sold it from the wallet (2026-12-12 BATON, ASTERINU). The
        trade is closed from that sale (its share of the ETH the sale brought in, when the owner's own coins went in
        the same sale) and the bot stops managing it. Two empty readings in a row, never one. When the sale can't be
        found, the trade is set aside as failed, out of the P&L."""
        try:
            held = await self.chain.balance_of(p.token_address, self.address)
        except Exception:
            return False
        if held > 0:
            self._gone.pop(p.id, None)
            return False
        self._gone[p.id] = self._gone.get(p.id, 0) + 1
        if self._gone[p.id] < 2:
            return False
        self._gone.pop(p.id, None)
        try:
            sale = await self._hand_sale(p)
        except Exception as exc:
            log.info("eth: %s: no transfer history (%s)", p.symbol, str(exc)[:120])
            sale = None
        if sale is None:
            p.status, p.closed_at, p.exit_reason = "failed", _now(), "sold_outside"
            p.error = "the wallet no longer holds this coin (sold outside the bot?): not counted in the P&L"
            await session.commit()
            log.warning("eth: %s no longer in the wallet: position set aside", p.symbol)
            await self.notify(f"[eth] ⚠️ ${p.symbol} is no longer in the wallet (sold by hand?): the bot stopped "
                              f"managing it and left it out of the P&L\n{p.token_address}")
            return True
        h, eth, share, at = sale
        usd = eth * await self.chain.eth_usd()
        # 2026-12-12 a copycat CALYPSO: its creator pulled the coins out of the wallet (transferFrom with no
        # allowance, to 0xdead) a minute after the buy. Nothing came back: that's not a sale, the coin took them.
        taken = eth <= 0
        p.status, p.closed_at, p.exit_reason = "closed", at or _now(), "taken" if taken else "manual"
        p.tokens_raw, p.proceeds_usd = "0", (p.proceeds_usd or 0) + usd
        p.pnl_usd = p.proceeds_usd - p.cost_usd
        p.fills = [*(p.fills or []), {"side": "sell", "sig": h, "eth": round(eth, 8), "usd": round(usd, 2),
                                      "reason": p.exit_reason, "share": round(share, 4), "at": (at or _now()).isoformat(),
                                      "note": "the coins left the wallet and no ETH came back: taken by the token's "
                                              "contract?" if taken else
                                              "sold by the owner from the wallet; found on chain by the trader"}]
        await session.commit()
        if taken:
            log.warning("eth: %s left the wallet with nothing back (%s): taken", p.symbol, h)
            await self.notify(f"[eth] 🚨 ${p.symbol}: the coins left the wallet and no ETH came back. Taken by the "
                              f"token's contract (a scam coin?), not sold. Lost ${p.cost_usd:.2f}\n"
                              f"https://etherscan.io/tx/{h}\n{p.token_address}")
            return True
        log.info("eth: %s sold by hand for $%.2f (P&L $%.2f, %s)", p.symbol, usd, p.pnl_usd, h)
        await self.notify(f"[eth] ✋ ${p.symbol} was sold from the wallet by hand: the bot's part fetched "
                          f"${usd:.2f}, P&L ${p.pnl_usd:+.2f}" + (f" ({share:.0%} of that sale)" if share < 0.999 else "")
                          + f"\nhttps://etherscan.io/tx/{h}")
        return True

    async def _can_take_coins(self, session, tok: Token) -> str | None:
        return await can_take_coins(session, tok, self.chain)

    async def _hand_sale(self, p: LivePosition) -> tuple[str, float, float, datetime | None] | None:
        """The last sale of this coin from the wallet that isn't one of the bot's: (tx, the bot's share of the ETH it
        brought in, that share, when). From the RPC's transfer history (Alchemy alchemy_getAssetTransfers)."""
        def transfers(**kw):
            return self.chain.rpc("alchemy_getAssetTransfers", [{"fromBlock": "0x0", "withMetadata": True, **kw}])

        mine = {str(f.get("sig") or "").lower() for f in (p.fills or [])} | {(p.buy_signature or "").lower()}
        out = [t for t in ((await transfers(fromAddress=self.address, contractAddresses=[p.token_address],
                                            category=["erc20"])) or {}).get("transfers", [])
               if t["hash"].lower() not in mine]
        if not out:
            return None
        h = out[-1]["hash"].lower()
        sent = sum(int((t.get("rawContract") or {}).get("value") or "0x0", 16) for t in out if t["hash"].lower() == h)
        got = await transfers(toAddress=self.address, category=["internal", "external"])
        eth = sum(float(t.get("value") or 0) for t in (got or {}).get("transfers", []) if t["hash"].lower() == h)
        share = min(1.0, int(p.tokens_raw or 0) / sent) if sent else 1.0
        stamp = (out[-1].get("metadata") or {}).get("blockTimestamp")
        at = datetime.fromisoformat(stamp.replace("Z", "+00:00")) if stamp else None
        return h, eth * share, share, at

    async def _market_value(self, p: LivePosition) -> float | None:
        """What the tokens left are worth at the market price (DexScreener's deepest pool), or None when there is no
        price to trust: no pool, or one too thin to say anything (a pulled pool is a real crash, not a broken quote)."""
        try:
            m = await self.chain.market(p.token_address)
            if not m or m[1] < GUARD_MIN_LIQ_X * (p.cost_usd or 0):
                return None
            return int(p.tokens_raw or 0) / 10 ** await self.chain.decimals(p.token_address) * m[0]
        except Exception as exc:                       # no second opinion: the probe check below still applies
            log.info("eth: no market price for %s: %s", p.symbol, str(exc)[:120])
            return None

    async def _quote_guard(self, p: LivePosition, value: float) -> bool:
        """True: hold this sale, the sell quote is far under the market value (2026-12-02 BUFFETT and 11-30 Fortnite2
        were sold at -96% / -100% on such quotes while the coins kept trading normally). A quote under
        ETH_GUARD_RATIO of the market value is not sold on; after ETH_GUARD_MAX_MINUTES of it the sale goes ahead
        anyway, so a coin whose price feed lags a real crash is still sold."""
        market = await self._market_value(p)
        if market is None or value >= self.s.eth_guard_ratio * market:
            self._held.pop(p.id, None)
            self._released.discard(p.id)
            return False
        now = _now()
        new = p.id not in self._held
        first = self._held.setdefault(p.id, now)
        waited = (now - first).total_seconds() / 60
        if waited >= self.s.eth_guard_max_minutes:       # kept until the sale or a sane quote: no new hour
            if p.id in self._released:
                return False
            self._released.add(p.id)
            log.warning("eth: %s quote $%.2f still far under the market $%.2f after %.0f min: selling", p.symbol, value,
                        market, waited)
            await self.notify(f"[eth] ⚠️ ${p.symbol}: the sell quote (${value:,.2f}) stayed far under the market value "
                              f"(${market:,.2f}) for {waited:.0f} min: selling anyway\n{p.token_address}")
            return False
        log.warning("eth: %s sell quote $%.2f is under %.0f%% of the market value $%.2f: holding (broken route?)",
                    p.symbol, value, self.s.eth_guard_ratio * 100, market)
        if new:
            await self.notify(f"[eth] 🛡 ${p.symbol}: not selling on a quote of ${value:,.2f} while the market values "
                              f"it at ${market:,.2f} (broken route?). Re-checking every "
                              f"{self.s.eth_check_seconds:g} s, selling anyway after "
                              f"{self.s.eth_guard_max_minutes:g} min\n{p.token_address}")
        return True

    async def _broken_route(self, p: LivePosition, q: dict[str, Any]) -> bool:
        """True when selling a tenth of the tokens is quoted at over BROKEN_RATIO times the per-token value of the full
        quote: the full-size route is broken, not the coin. False when the probe agrees, or can't be had."""
        whole = int(p.tokens_raw or 0)
        part = whole // 10
        if part <= 0:
            return False
        probe = await self.chain.route(p.token_address, NATIVE, part)
        if not probe:
            return False
        full_each = float(q.get("amountOutUsd") or 0) / whole
        probe_each = float(probe.get("amountOutUsd") or 0) / part
        return probe_each > BROKEN_RATIO * max(full_each, 1e-30)

    async def sell(self, session, p: LivePosition, q: dict[str, Any], reason: str) -> None:
        gas_usd = float(q.get("gasUsd") or 0)
        if self.mode == "dry":
            h, got_usd = f"dry-{int(time.time() * 1000)}", float(q.get("amountOutUsd") or 0) - gas_usd
        else:
            eth_usd = await self.chain.eth_usd()
            before = int(await self.chain.rpc("eth_getBalance", [self.address, "latest"]), 16)
            await self.ensure_allowance(p.token_address, q)
            try:
                h = await self.send_swap(q, value_wei=0)
            except WouldRevert as exc:
                log.warning("eth: sell %s would revert (%s): new route, one more try", p.symbol, str(exc)[:120])
                await asyncio.sleep(2)
                q = await self.chain.route(p.token_address, NATIVE, int(p.tokens_raw)) or q
                h = await self.send_swap(q, value_wei=0)
            after = int(await self.chain.rpc("eth_getBalance", [self.address, "latest"]), 16)
            got_usd = (after - before) / 1e18 * eth_usd       # net of the gas actually paid
        p.tokens_raw = "0"
        p.proceeds_usd = (p.proceeds_usd or 0) + got_usd
        p.pnl_usd = p.proceeds_usd - p.cost_usd
        p.status, p.closed_at, p.exit_reason, p.error = "closed", _now(), reason, None
        p.fills = [*(p.fills or []), {"side": "sell", "sig": h, "usd": round(got_usd, 2), "reason": reason,
                                      "quoted_usd": round(float(q.get("amountOutUsd") or 0), 2),
                                      "gas_usd": round(gas_usd, 4), "at": _now().isoformat()}]
        await session.commit()
        log.info("eth: SELL %s %s for $%.2f, P&L $%.2f (%s)", p.symbol, reason, got_usd, p.pnl_usd, h)
        await self.notify(f"[eth{' dry' if self.mode == 'dry' else ''}] 💰 Sold ${p.symbol} for ${got_usd:,.2f} · "
                          f"{reason.replace('_', ' ')}\nClosed: P&L {'+' if p.pnl_usd >= 0 else '−'}"
                          f"${abs(p.pnl_usd):,.2f} ({p.pnl_usd / p.cost_usd * 100:+.0f}%)\n{p.token_address}\n"
                          f"{self._tx(h)}")

    # ---- live sending ---------------------------------------------------------------------------------------
    async def ensure_allowance(self, token: str, q: dict[str, Any]) -> None:
        built = await self.chain.build(q, self.address)
        spender = self._router(built)
        need = int(q.get("amountIn") or 0)
        if await self.chain.allowance(token, self.address, spender) >= need:
            return
        data = "0x095ea7b3" + _word(spender) + hex(MAX_UINT)[2:].rjust(64, "0")
        h = await self.send_tx(token, data, 0, 80_000)
        log.info("eth: approved %s for the KyberSwap router (%s)", token[:10], h)

    def _router(self, built: dict[str, Any]) -> str:
        """The aggregator's router, only if it is on ETH_ROUTER_ALLOWLIST (its answer is untrusted input)."""
        router = str(built.get("routerAddress") or "")
        if router.lower() not in {a.lower() for a in self.s.eth_router_allowlist}:
            raise EthError(f"router {router[:12]} is not on ETH_ROUTER_ALLOWLIST: not signing")
        return router

    async def send_swap(self, q: dict[str, Any], value_wei: int, on_sent=None) -> str:
        """Build through the aggregator and sign, but only for an allowed router and exactly the ETH we meant to
        send (value_wei: the buy amount, 0 for a sell)."""
        built = await self.chain.build(q, self.address)
        router = self._router(built)
        value = int(built.get("transactionValue") or 0)
        if value != value_wei:
            raise EthError(f"aggregator asked to send {value} wei, expected {value_wei}: not signing")
        if int(q.get("amountIn") or 0) not in (0, value_wei) and value_wei:
            raise EthError("aggregator route is for another amount: not signing")
        gas = int(int(built.get("gas") or 400_000) * 1.3)
        if not 21_000 <= gas <= 3_000_000:
            raise EthError(f"gas {gas} out of range: not signing")
        try:                                           # a swap that would fail is never sent (the relay drops it after
            await self.chain.rpc("eth_call", [{"from": self.address, "to": router, "data": built["data"],  # ~5 min)
                                               "value": hex(value)}, "latest"])
        except EthError as exc:
            raise WouldRevert(f"swap fails in simulation: {str(exc)[:160]}") from exc
        return await self.send_tx(router, built["data"], value, gas, on_sent=on_sent)

    async def send_tx(self, to: str, data: str, value: int, gas: int, on_sent=None) -> str:
        """Sign an EIP-1559 transaction, send it through ETH_SEND_URL, wait for its receipt on ETH_RPC_URL."""
        nonce = int(await self.chain.rpc("eth_getTransactionCount", [self.address, "pending"]), 16)
        tip = int(await self.chain.rpc("eth_maxPriorityFeePerGas", []), 16)
        tip = max(tip, int(self.s.eth_min_priority_gwei * 1e9))   # 2026-12-12 the node suggested 7 wei
        base = int((await self.chain.rpc("eth_getBlockByNumber", ["latest", False]))["baseFeePerGas"], 16)
        from eth_utils import to_checksum_address

        # 2026-12-12 BATON: the token approval before the first live sell was refused ("invalid fields: to"): token
        # addresses are stored lower case and the signer wants the checksummed form (the router's already was)
        tx = {"chainId": 1, "type": 2, "nonce": nonce, "to": to_checksum_address(to), "value": value, "data": data,
              "gas": gas,
              "maxPriorityFeePerGas": tip, "maxFeePerGas": 2 * base + tip}
        signed = self.acct.sign_transaction(tx)
        raw = "0x" + bytes(signed.raw_transaction).hex()
        h = await self._send_raw(raw, "0x" + bytes(signed.hash).hex())
        if on_sent is not None:
            await on_sent(h)
        t0 = time.monotonic()
        status = None
        while True:
            rec = await self.chain.rpc("eth_getTransactionReceipt", [h])
            if rec:
                if int(rec.get("status") or "0x0", 16) != 1:
                    raise EthError(f"transaction {h} reverted")
                return h
            waited = time.monotonic() - t0
            if waited >= RECEIPT_WAIT_S:
                # a private transaction can still land after this: giving up while the relay holds it would leave
                # coins the bot doesn't know it has, so wait for the relay's own verdict (Flashbots only)
                status = await self._relay_status(h)
                if status is None or status.get("status") != "PENDING" or waited >= RELAY_WAIT_S:
                    break
            await asyncio.sleep(3)
        why = ""
        if status:
            why = f": relay says {status.get('status')}" + (f" ({status['simError']})" if status.get("simError") else "")
        raise EthError(f"transaction {h} not confirmed after {time.monotonic() - t0:.0f} s{why}")

    async def _relay_status(self, h: str) -> dict[str, Any] | None:
        """Flashbots Protect's view of a transaction it was sent (PENDING / INCLUDED / FAILED ...), else None."""
        if "flashbots" not in (self.s.eth_send_url or ""):
            return None
        try:
            r = await self.chain.http.get(f"{PROTECT_STATUS}/{h}", timeout=10)
            return r.json() if r.status_code == 200 else None
        except Exception:
            return None

    async def _send_raw(self, raw: str, local_hash: str) -> str:
        """Send one signed transaction: ETH_SEND_URL first, then each ETH_SEND_FALLBACK_URLS (private relays too, so a
        swap never falls back to the public mempool), SEND_TRIES times each. Resending the same signed bytes is safe:
        one nonce, so it is mined at most once. 2026-12-12: the first live buy died on one Flashbots Protect
        "mev-share service error" and the signal was gone."""
        urls = list(dict.fromkeys(u for u in [self.s.eth_send_url or self.s.eth_rpc_url, *self.s.eth_send_fallback_urls]
                                  if u))
        errors: list[str] = []
        for url in urls:
            for attempt in range(SEND_TRIES):
                try:
                    return await self.chain.rpc("eth_sendRawTransaction", [raw], url=url) or local_hash
                except (EthError, httpx.HTTPError, ValueError) as exc:
                    msg = str(exc)
                    if "already known" in msg.lower():       # an earlier try got through
                        return local_hash
                    errors.append(f"{url.split('/')[2]}: {msg[:120]}")
                    log.warning("eth: send via %s failed (%d/%d): %s", url.split("/")[2], attempt + 1, SEND_TRIES,
                                msg[:200])
                    await asyncio.sleep(SEND_RETRY_S * (attempt + 1))
        raise EthError("eth_sendRawTransaction failed everywhere: " + " | ".join(errors)[:260])


def _utc(dt):
    from app.repository import utc

    return utc(dt)


# A stopping worker starts no new trade, and waits for one already running (app/shutdown.py). A refused buy is just
# not made; a refused sell leaves the position open for the next worker.
async def can_take_coins(session, tok: Token, chain: "EthChain") -> str | None:
    """A reason to skip when the coin's creator or owner can move anyone's coins without their approval: a
    transferFrom from a big holder (the pool) with no allowance, simulated with eth_call, must fail. 2026-12-12 a
    copycat CALYPSO passed every security check (GoPlus clean, open source, sells fine) and its creator took the
    bot's coins a minute after the buy. Nothing to check (no creator / holder known, the RPC down) = no verdict,
    the other checks decide. Used by the trader and by the signal_eth_rt_safe paper."""
    from app.models import SecurityAudit

    raw = (await session.execute(select(SecurityAudit.raw).where(SecurityAudit.token_id == tok.id))).scalar()
    gp = (raw or {}).get("goplus") or {} if isinstance(raw, dict) else {}
    zero = {"", "0x" + "0" * 40, "0x000000000000000000000000000000000000dead"}
    who = {a.lower() for a in (gp.get("creator_address"), gp.get("owner_address")) if a and a.lower() not in zero}
    holders = [h.get("address", "").lower() for h in (gp.get("holders") or []) if isinstance(h, dict)]
    holder = next((h for h in holders if h and h not in who and h not in zero), None)
    if not who or not holder:
        return None
    try:
        bal = await chain.balance_of(tok.address, holder)
        if bal <= 0:
            return None
        amount = max(1, bal // 10 ** 6)
        data = ("0x23b872dd" + holder[2:].rjust(64, "0") + "000000000000000000000000000000000000dead".rjust(64, "0")
                + hex(amount)[2:].rjust(64, "0"))
        for a in sorted(who):
            try:
                out = await chain.rpc("eth_call", [{"from": a, "to": tok.address, "data": data}, "latest"])
            except EthError:
                continue                                  # reverted: no allowance, no transfer, as it should be
            if out is not None and (out in ("0x", "") or int(out, 16) != 0):   # done (or no bool returned)
                return f"its creator {a[:10]} can take holders' coins (transferFrom with no allowance)"
    except Exception as exc:
        log.info("eth: no take-coins check for %s: %s", tok.symbol, str(exc)[:120])
    return None


from app import shutdown as _shutdown  # noqa: E402

EthSignalTrader.buy = _shutdown.guarded("eth buy", lambda exc: False)(EthSignalTrader.buy)    # type: ignore[method-assign]
EthSignalTrader.sell = _shutdown.guarded("eth sell", lambda exc: None)(EthSignalTrader.sell)  # type: ignore[method-assign]
