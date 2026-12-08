"""Live copy trading on Solana: buy when a leader wallet buys, sell the same share when it sells.

REAL MONEY when LIVE_MODE=live. Safety rails, all enforced here:
  * LIVE_SIZE_USD per buy, and the cost of all open positions never exceeds LIVE_MAX_OPEN_USD
  * new buys pause after LIVE_MAX_DAILY_LOSS_USD of realized loss in 24h, or with /live off in Telegram
  * a leader buy older than MAX_TRADE_AGE_SECONDS when we see it is skipped (we would buy far too late)
  * tokens below LIVE_MIN_LIQUIDITY_USD are skipped; one position per token
  * sells keep mirroring even while buys are paused, so positions are never stranded
LIVE_MODE=dry runs the same logic against real Jupiter quotes but never signs or sends a transaction.

Swaps go through Jupiter (https://dev.jup.ag/docs/swap-api): quote -> swap transaction -> sign -> send.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.models import Chain, LivePosition, TrackerCursor, WalletTrade
from app.repository import utc

log = logging.getLogger("live")
_BACKGROUND: set[asyncio.Task] = set()     # shadow checks in flight (kept referenced until done)

SOL_MINT = "So11111111111111111111111111111111111111112"
LAMPORTS = 1_000_000_000
HAND_BUY_TRIES = 5      # lookups of a wallet surplus before it is left as a transfer in
PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMPSWAP_PROGRAM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
PUMPPORTAL_TRADE = "https://pumpportal.fun/api/trade-local"
# Helius Sender (2026-11-23): sends over Helius's staked connection (swqos_only) so a transaction lands sooner than
# through a plain RPC (confirmations took 0.5-14 s). It needs a tip transfer to one of these accounts in the
# transaction, plus a compute-unit price (PumpPortal's transactions carry one).
SENDER_TIP_ACCOUNTS = (
    "4ACfpUFoaSD9bfPdeu6DBt89gB6ENTeHBXCAi87NhDEE", "D2L6yPZ2FmmmTKPgzaMKdhu6EWZcTpLy1Vhx8uvZe7NZ",
    "9bnz4RShgq1hAnLnZbP8kbgBg1kEmcJBYQq3gQbmnSta", "5VY91ws6B2hMmBFRsXkoAAdsPHBJwRfBht4DXox3xkwn",
    "2nyhqdwKcJZR2vcqCyrYsaPVdAnFoJjiksCXJ7hfEYgD", "2q5pghRs6arqVjRvT5gfgWfWcHWmw1ZuCzphgd5KfWGJ",
    "wyvPkWjVZz1M8fHQnMMCDTQDbkManefNNhweYk5WkcF", "3KCKozbAaF75qEU33jtzozcJ29yJuaLJTy2jFdzUY8bT",
    "4vieeGHPYPG2MmyPRcYjdiDmmhN3ww7hsFNap8pVN3Ey", "4TQLFNWK8AovT1gFvda5jfw2oJeRMKEmw7aH6MGBJ3or",
)
TX_MAX_BYTES = 1232


def sender_url(s: Any) -> str | None:
    """Helius Sender's endpoint with our Helius key (50 sends/s instead of 1) when LIVE_SENDER is on."""
    from urllib.parse import parse_qs, urlencode, urlparse

    if not s.live_sender or not s.live_sender_url:
        return None
    q: dict[str, str] = {}
    if s.live_sender_swqos_only:
        q["swqos_only"] = "true"
    key = (parse_qs(urlparse(s.live_rpc_url or "").query).get("api-key") or [None])[0]
    if key:
        q["api-key"] = key
    return s.live_sender_url + ("?" + urlencode(q) if q else "")


_ALTS: dict[str, list[Any]] = {}       # address lookup table -> its addresses (PumpPortal's tables don't change)
_LOCAL_BAD: dict[str, float] = {}       # mint -> when our own transaction for it failed its simulation
LOCAL_BAD_SECONDS = 600.0


class _Built:
    """Our own transaction (app/pump_tx.py) where PumpPortal's response is expected: `.content` is the tx."""

    def __init__(self, content: bytes) -> None:
        self.content = content


def with_tip(tx_bytes: bytes, kp: Any, tip_lamports: int, tables: dict[str, list[Any]] | None = None) -> str | None:
    """PumpPortal's unsigned transaction with a Sender tip appended, signed (base64); None when it can't be done
    (a lookup table not loaded, too big): the caller sends it the old way. `tables`: the addresses of the lookup
    tables the transaction uses (PumpPortal's use one)."""
    import random

    from solders.address_lookup_table_account import AddressLookupTableAccount
    from solders.instruction import AccountMeta, Instruction
    from solders.message import MessageV0
    from solders.pubkey import Pubkey
    from solders.system_program import TransferParams, transfer
    from solders.transaction import VersionedTransaction

    tables = _ALTS if tables is None else tables
    try:
        msg = VersionedTransaction.from_bytes(tx_bytes).message
        if not isinstance(msg, MessageV0):
            return None
        static = list(msg.account_keys)
        writable_loaded, readonly_loaded, alts = [], [], []
        for lk in msg.address_table_lookups:
            addrs = tables.get(str(lk.account_key))
            if addrs is None:
                return None
            writable_loaded += [addrs[i] for i in bytes(lk.writable_indexes)]
            readonly_loaded += [addrs[i] for i in bytes(lk.readonly_indexes)]
            alts.append(AddressLookupTableAccount(lk.account_key, addrs))
        keys = static + writable_loaded + readonly_loaded
        h, n = msg.header, len(static)
        signers, ro_signed, ro_unsigned = (h.num_required_signatures, h.num_readonly_signed_accounts,
                                           h.num_readonly_unsigned_accounts)

        def writable(i: int) -> bool:
            if i < n:
                return i < signers - ro_signed or signers <= i < n - ro_unsigned
            return i < n + len(writable_loaded)

        ixs = [Instruction(keys[ci.program_id_index], bytes(ci.data),
                           [AccountMeta(keys[i], i < signers, writable(i)) for i in bytes(ci.accounts)])
               for ci in msg.instructions]
        payer = kp.pubkey()
        if static[0] != payer:
            return None
        ixs.append(transfer(TransferParams(from_pubkey=payer, to_pubkey=Pubkey.from_string(
            random.choice(SENDER_TIP_ACCOUNTS)), lamports=int(tip_lamports))))
        raw = bytes(VersionedTransaction(MessageV0.try_compile(payer, ixs, alts, msg.recent_blockhash), [kp]))
    except Exception as exc:
        log.info("sender tip not added: %s", str(exc)[:120])
        return None
    return base64.b64encode(raw).decode() if len(raw) <= TX_MAX_BYTES else None
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
PUMPPORTAL_FEE = 0.005      # PumpPortal's own fee on each trade (included in the simulated SOL spent)
MAX_TRADE_AGE_SECONDS = 180
# a mirrored wallet's coin is bought once in this window (user's request 2026-11-26: 5Y9pyD flipped RASMR four times
# in 12 minutes; the two copies we caught lost $26, each sell landing seconds after its dump)
MIRROR_ONE_BUY_HOURS = 24
MAX_SELL_ATTEMPTS = 8
CURSOR = "live:wallet_trades"
MANUAL = "manual"                # leader_wallet of a position the owner opened by hand (no leader to follow)
PAUSED = "live:paused"
PUBKEY = "live:pubkey"
HEARTBEAT = "live:heartbeat"     # + ":<account>": ISO time of the last engine step (see deploy/monitor)


# RPC methods that put a transaction on the network: refused outright by a dry executor (JupiterExecutor._may_send)
SEND_METHODS = frozenset({"sendTransaction", "sendBundle", "sendRawTransaction"})


class SwapError(Exception):
    pass


class RpcBusy(SwapError):
    """The RPC kept saying 429 / 503 (rate limit) after the quick retries in JupiterExecutor._rpc."""


class QuoteRefused(SwapError):
    """The independent quote check (app/quote_check.py) refused a Jupiter quote: nothing was built or sent."""


class Dropped(SwapError):
    """The transaction's blockhash expired without it landing: nothing happened on-chain, safe to retry."""


class StopRefused(SwapError):
    """The worker is stopping (app/shutdown.py): this trade was not started, nothing was built or sent. Not a failed
    trade: no failed row, no sell_failed, no alert; the work stays for the next worker where it can."""


class SlippageError(Dropped):
    """Price moved past the allowed slippage (Jupiter error 6001 / 0x1771): nothing was swapped, retry."""


def _is_slippage(err: object) -> bool:
    s = str(err)
    return "0x1771" in s or "'Custom': 6001" in s or "Custom(6001)" in s


def _pump_slippage(err: object) -> bool:
    """pump.fun's own price checks (6002 too much SOL asked, 6003 too little SOL out, 6004): the price moved, our
    transaction is fine."""
    s = str(err)
    return any(f"'Custom': {c}" in s or f"Custom({c})" in s for c in (6002, 6003, 6004))


# mints PumpPortal can't buy (non-SOL quote, unsupported pool): Jupiter straight away for a while
_NO_DIRECT: dict[str, float] = {}
NO_DIRECT_SECONDS = 1800.0


class DirectUnavailable(Exception):
    """The direct pump.fun / PumpSwap buy could not even be prepared (no price, no transaction): nothing was
    sent, so the buy falls back to Jupiter."""


class JupiterBetter(Exception):
    """Best route: Jupiter's quote beats the prepared PumpPortal buy after fees. Nothing was sent."""

    def __init__(self, quote: dict[str, Any], edge: float) -> None:
        super().__init__(f"Jupiter {edge * 100:+.2f}% after fees")
        self.quote, self.edge = quote, edge


ATA_RENT_SOL = 0.00203928       # a new token account's rent: both routes pay it on a first buy


def _ca(mint: str | None) -> str:
    """A coin's address and its page, on their own lines, for a Telegram alert (user's request 2026-11-25: every
    alert about a coin, bought or skipped, carries its address to open it)."""
    if not mint:
        return ""
    page = f"https://pump.fun/coin/{mint}" if mint.endswith("pump") else f"https://dexscreener.com/solana/{mint}"
    return f"\n{mint}\n{page}"


def security_line(facts: dict[str, Any] | None, top10_pct: float | None, rug: dict[str, Any] | None) -> str:
    """A curve coin's safety at a glance, one line under its alert (user's request 2026-11-25). pump.fun revokes
    mint and freeze on every coin, so what matters on the curve: what the dev holds and did, how concentrated the
    holders are, how many wallets are buying, how fast it got here, and RugCheck's own danger flags."""
    f = facts or {}
    parts: list[str] = []
    if f.get("dev_pct") is not None:
        parts.append(f"dev bought {float(f['dev_pct']):.1f}%" + (", sold" if f.get("dev_sold") else ""))
    elif f.get("dev_sold"):
        parts.append("dev sold")
    if top10_pct is not None:
        parts.append(f"top10 hold {top10_pct:.0f}%")
    if f.get("buyers_60s") is not None:
        parts.append(f"{f['buyers_60s']} buyers in 60s")
    if f.get("secs_to_level") is not None and f.get("level_at") is not None:
        parts.append(f"{float(f['level_at']):.0f}% in {float(f['secs_to_level']):.0f}s")
    if f.get("copycat"):
        parts.append("copycat name")
    if rug:
        score = rug.get("score_normalised") if rug.get("score_normalised") is not None else rug.get("score")
        bad = [str(r.get("name")) for r in rug.get("risks") or []
               if isinstance(r, dict) and str(r.get("level", "")).lower() == "danger" and r.get("name")]
        if rug.get("rugged") is True:
            bad.insert(0, "RUGGED")
        txt = f"RugCheck {float(score):.0f}" if isinstance(score, (int, float)) else "RugCheck"
        parts.append(txt + (": " + ", ".join(bad[:3]) if bad else ", no danger flags"))
    return f"\n🔒 {' · '.join(parts)}" if parts else ""


def sell_gap_text(f: Any) -> str:
    """What a sale got against the quote it was sent on (route, slippage, MEV, fees), as one alert line."""
    q = getattr(f, "quoted_sol", None)
    if not q or q <= 0:
        return ""
    gap = f.sol - q
    usd = f", {gap * f.sol_price:+.2f} USD" if f.sol_price else ""
    return (f"\nQuote {q:.4f} SOL via {getattr(f, 'route', None) or '?'}, got {f.sol:.4f} "
            f"({gap / q * 100:+.1f}%{usd})")


def rules_text(ld: Leader, eng: Any) -> str:
    """One line of a wallet's options as the engine runs them, for the Telegram note."""
    if not ld.enabled:
        return "OFF (no new buys; open positions still follow its sells)"
    size = ld.size_usd or eng.a.size_usd
    buy = [f"entry ${size:g}"]
    if ld.max_chase_pct is not None:
        buy.append(f"chase +{ld.max_chase_pct:g}%")
    if ld.unconditional:
        buy.append("no checks")
    if ld.new_tokens_only:
        buy.append("new tokens only")
    if ld.one_buy_day if ld.one_buy_day is not None else ld.mirror:
        buy.append("1 buy/coin/day")
    out = []
    if ld.quick_exit:
        out.append("quick exit")
    if ld.ignore_sells:
        out.append("ignores its sells")
    elif ld.mirror:
        out.append("mirror")
    if ld.take_capital:
        goal = ld.take_capital_x or (1 + (eng._take_capital_target() or 0) / 100 if eng._take_capital_target() else None)
        if goal:
            out.append(f"capital at {goal:g}x")
    if ld.full_exit_x:
        out.append(f"all out at {ld.full_exit_x:g}x")
    on = ld.stop if ld.stop is not None else not ld.mirror
    if on:
        sl = ld.stop_pct if ld.stop_pct is not None else eng.s.live_copy_sl_pct
        if sl is not None:
            out.append(f"stop {sl:g}%")
    if ld.trail_pct:
        out.append(f"trailing {ld.trail_pct:g}%")
    if ld.max_hours:
        out.append(f"{ld.max_hours:g} h")
    return " · ".join(buy) + " | " + (" · ".join(out) or "its sells")


def route_edge_buy(pp_tokens: int, pp_sol: float, jup_tokens: int, jup_sol: float) -> float:
    """How much more Jupiter gives per SOL than PumpPortal, all costs included (+0.02 = 2% more tokens)."""
    if pp_tokens <= 0 or pp_sol <= 0 or jup_sol <= 0:
        return 0.0
    return (jup_tokens / jup_sol) / (pp_tokens / pp_sol) - 1


def route_edge_sell(pp_sol_out: float, jup_sol_out: float) -> float:
    """How much more SOL Jupiter brings than PumpPortal for the same tokens, fees included (+ = Jupiter)."""
    if pp_sol_out <= 0:
        return 1.0 if jup_sol_out > 0 else 0.0
    return jup_sol_out / pp_sol_out - 1


class ChaseError(Exception):
    """The price already ran too far past the leader's: skip instead of buying the top."""

    def __init__(self, pay: float, limit: float) -> None:
        super().__init__(f"price ran: would pay {pay:.4g} vs limit {limit:.4g}")
        self.pay, self.limit = pay, limit


# Seconds spent in each step of the buy being made in this task (see JupiterExecutor.buy); None = not timing.
_TIMING: ContextVar[dict[str, float] | None] = ContextVar("_TIMING", default=None)
# Speed over price (real curve trades, 2026-11-23): pump coins go straight to PumpPortal, without waiting for a
# Jupiter quote to compare (that wait cost 2-4 s a buy, for 0.2-1.9 % better prices, on coins moving 30 % in seconds)
_FAST: ContextVar[bool] = ContextVar("_FAST", default=False)


def _took(step: str, seconds: float) -> None:
    d = _TIMING.get()
    if d is not None:
        d[step] = round(d.get(step, 0.0) + seconds, 2)


@dataclass
class Fill:
    signature: str
    sol: float           # SOL spent (buy) or received (sell)
    tokens_raw: int      # tokens received (buy) or sold (sell)
    sol_price: float     # USD per SOL at the time
    timing: dict[str, float] | None = None   # buy: seconds per step (quote, swap build, confirm, ...)
    # sell (user's request 2026-11-29: Phantom showed $30 more than a bot sale): the SOL the chosen route quoted
    # for what was sold, and which route; sol vs quoted_sol is the slippage, MEV and fees the sale paid
    quoted_sol: float | None = None
    route: str | None = None

    @property
    def usd(self) -> float:
        return self.sol * self.sol_price


class Executor(Protocol):
    mode: str
    pubkey: str | None

    async def sol_balance(self) -> float: ...
    async def sol_price(self) -> float: ...
    async def buy(self, mint: str, usd: float, max_price: float | None = None,
                  slippage_bps: int | None = None) -> Fill: ...
    async def sell(self, mint: str, tokens_raw: int) -> Fill: ...
    async def token_balance(self, mint: str) -> int: ...
    async def close(self) -> None: ...
    # optional (live only): token decreases in the wallet's own history, see JupiterExecutor.wallet_sales


def load_keypair(secret: str):
    from solders.keypair import Keypair

    secret = secret.strip()
    if secret.startswith("["):
        return Keypair.from_bytes(bytes(json.loads(secret)))
    return Keypair.from_base58_string(secret)


@dataclass
class Leader:
    """A smart wallet an account copies, with its own options."""
    wallet: str
    label: str = ""
    unconditional: bool = False      # no liquidity / chase / scanner checks
    new_tokens_only: bool = False    # copy only tokens it did not hold before
    size_usd: float | None = None    # entry size for this leader; None = the account's
    enabled: bool = True             # off: no new buys from it; its open positions still follow its sells
    max_chase_pct: float | None = None   # never pay more than this % above its price; None = account default
    quick_exit: bool = False         # its positions sell all at +TP / -SL / time / its first sell (no 2x rule)
    ignore_sells: bool = False       # never sell because it sells (too fast to follow); exits come from the rules
    quick_tp_pct: float | None = None    # quick exit for this wallet: take profit at +%  (None = LIVE_QUICK_TP_PCT)
    quick_sl_pct: float | None = None    # stop loss at -% (a negative number; None = LIVE_QUICK_SL_PCT)
    quick_hours: float | None = None     # time limit in hours (None = LIVE_QUICK_MAX_HOLD_MINUTES)
    # mirror (user's request 2026-11-26, for 5Y9pyD): every time it sells, sell the same share of what we hold; no
    # copy stop loss, no "the rest waits for its full exit". The account's take-capital still applies (user's choice
    # 2026-11-26: at 2x take the cost back, the rest keeps mirroring). Max hold still applies.
    mirror: bool = False
    # take the cost back at the account's take-capital target (2x) on this wallet's positions; off: never
    # (user's request 2026-11-26: a switch per wallet on the Accounts page)
    take_capital: bool = True
    # The wallet's own exit rules, each one on its own (user's request 2026-11-26), whichever comes first:
    take_capital_x: float | None = None  # take the cost back at this multiple (2 = 2x); None = the account's target
    full_exit_x: float | None = None     # sell everything at this multiple of our entry (3 = 3x); None = off
    stop: bool | None = None             # stop loss on / off; None = as before (on, except mirrored wallets)
    stop_pct: float | None = None        # the stop, % under our entry (negative); None = LIVE_COPY_SL_PCT
    trail_pct: float | None = None       # trailing stop: sell everything this % under the highest price since the buy
    max_hours: float | None = None       # sell everything after this many hours; None = only the account's max hold
    one_buy_day: bool | None = None      # one buy per coin a day; None = as before (mirrored wallets only)


_FROM_SETTINGS = object()


@dataclass
class Account:
    """One trading wallet with its own budget. "main" uses the LIVE_* settings."""
    name: str
    size_usd: float
    max_open_usd: float
    max_daily_loss_usd: float
    wallets: list[str]
    private_key: str | None = None
    # Per-leader options. Empty (accounts from the environment): LIVE_UNCONDITIONAL_WALLETS etc. apply
    leaders: dict[str, Leader] = field(default_factory=dict)
    paused: bool = False                       # no new buys for this account; sells keep working
    take_capital_at_pct: Any = _FROM_SETTINGS  # None = off
    max_hold_hours: int | None = None          # None = LIVE_MAX_HOLD_HOURS
    user_chat_id: str | None = None            # owner's own Telegram chat (registered users), never told the leader
    user_lang: str = "ar"                      # language of those notes
    curve_strategy: str | None = None          # curve rule traded for real (app/curve_live.py); None = none
    # curve rules ON -> {"size_usd", "exit_at", "tp_pct"} (None: the account's entry / the rule's exit / none);
    # a plain number is the entry alone
    curve_bots: dict[str, Any] = field(default_factory=dict)
    dry: bool = False                          # always simulated (real quotes, nothing signed), even in live mode

    def __post_init__(self) -> None:
        if self.curve_strategy and not self.curve_bots:
            self.curve_bots = {self.curve_strategy: None}


# What a user is told about an exit: never which wallet, only what happened
USER_REASON = {"full_exit": "profit target", "trailing_stop": "trailing stop", "time_limit": "time limit",
               "leader_sold": "exit signal", "leader_trim": "partial exit", "take_capital": "capital taken back",
               "sold_by_hand": "sold by hand", "manual": "sold from your page", "max_hold": "max hold time",
               "time_stop": "time limit, no profit", "take_profit": "profit target", "stop_loss": "stop loss",
               "quick_time": "time limit", "your_target": "your target", "your_stop": "your stop loss"}
USER_REASON_AR = {"full_exit": "وصل هدف الربح", "trailing_stop": "وقف متحرك", "time_limit": "انتهى الوقت",
                  "leader_sold": "إشارة خروج", "leader_trim": "خروج جزئي", "take_capital": "سحب رأس المال",
                  "sold_by_hand": "اتباعت يدوي", "manual": "اتباعت من صفحتك", "max_hold": "انتهت مدة الاحتفاظ",
                  "time_stop": "انتهى الوقت من غير ربح", "take_profit": "وصل هدف الربح", "stop_loss": "وقف الخسارة",
                  "quick_time": "انتهى الوقت", "your_target": "وصل هدفك", "your_stop": "وقف الخسارة بتاعك"}


def user_note(lang: str, key: str, **v) -> str:
    """Texts sent to a registered user's own chat, in their language. Never mention the leader."""
    ar = lang != "en"
    if key == "bought":
        return (f"✅ صفقة جديدة: اشترينا ${v['sym']} بـ ${v['usd']:,.2f}\n{v['tx']}" if ar else
                f"✅ New trade: bought ${v['sym']} for ${v['usd']:,.2f}\n{v['tx']}")
    if key == "sold":
        reason = (USER_REASON_AR if ar else USER_REASON).get(v["reason"], v["reason"].replace("_", " "))
        if v["done"]:
            p = v["pnl"]
            tail = (f"\nالصفقة اتقفلت: {'+' if p >= 0 else '−'}${abs(p):,.2f}" if ar else
                    f"\nClosed: P&L {'+' if p >= 0 else '−'}${abs(p):,.2f}")
        else:
            left = 100 - v["share"] * 100
            tail = f"\nلسه معاك {left:.0f}% من الصفقة" if ar else f"\nStill holding {left:.0f}% of the position"
        icon = "🏁" if v["done"] else "💰"
        return (f"{icon} بعنا {v['share'] * 100:.0f}% من ${v['sym']} بـ ${v['usd']:,.2f} · {reason}{tail}\n{v['tx']}" if ar
                else f"{icon} Sold {v['share'] * 100:.0f}% of ${v['sym']} for ${v['usd']:,.2f} · {reason}{tail}\n{v['tx']}")
    if key == "low_sol":
        return ("⏸ صفقة اتعدت: مفيش SOL كفاية في محفظة التداول. حوّل SOL عشان التداول يكمل." if ar else
                "⏸ A trade was skipped: not enough SOL in your trading wallet. Deposit SOL to keep trading.")
    if key == "loss_limit":
        return ("⏸ وصلت لأقصى خسارة في 24 ساعة: مفيش صفقات جديدة لحد ما الحد يفضى. الصفقات المفتوحة بتتقفل عادي."
                if ar else "⏸ Your max loss for 24 h is reached: no new trades until it clears. "
                           "Open trades still close as usual.")
    if key == "hand":
        return ("🧾 البيع اللي عملته من محفظتك اتحسب:\n" if ar else
                "🧾 Sales you made in your wallet are now counted:\n") + v["lines"]
    raise KeyError(key)


def accounts_from_settings(s: Settings) -> list[Account]:
    out = [Account("main", s.live_size_usd, s.live_max_open_usd, s.live_max_daily_loss_usd,
                   list(s.live_wallets), s.live_private_key)]
    for cfg in s.live_accounts:
        name = str(cfg.get("name", "")).strip().lower()
        if not re.fullmatch(r"[a-z0-9_]{1,24}", name) or name == "main" or any(a.name == name for a in out):
            log.error("live: bad or duplicate account name %r in LIVE_ACCOUNTS", name)
            continue
        size = float(cfg.get("size_usd", s.live_size_usd))
        max_open = float(cfg.get("max_open_usd", size * 5))
        out.append(Account(
            name, size, max_open, float(cfg.get("max_daily_loss_usd", max_open / 2)),
            list(cfg.get("wallets") or s.live_wallets),
            os.environ.get(f"LIVE_PRIVATE_KEY_{name.upper()}") or cfg.get("private_key"),
        ))
    return out


def _acct(name: str):
    """SQL filter for one account's positions (rows from before accounts existed belong to main)."""
    if name == "main":
        return or_(LivePosition.account.is_(None), LivePosition.account == "main")
    return LivePosition.account == name


def _key(base: str, account: str) -> str:
    return base if account == "main" else f"{base}:{account}"


class JupiterGate:
    """One gate for every Jupiter call in the process: all accounts share the free API's per-IP limit.

    Calls are spaced at least `interval` seconds apart; a 429 is retried with backoff (Retry-After honoured)
    instead of failing the trade.
    """

    def __init__(self, interval: float | None = None, retries: int = 4) -> None:
        self.interval, self.retries = interval or 1.1, retries
        self._fixed = interval is not None   # tests pass their own spacing; otherwise it comes from the settings
        self._key: str | None = None
        self._ready = False
        self._lock = asyncio.Lock()
        self._last = 0.0
        self._waiting = 0           # calls queued for a slot right now
        self._urgent = 0            # of those, real-money calls: dry-run calls wait until none is queued
        self._cool_until = 0.0      # after a 429, background calls stay away for a while

    def _setup(self) -> None:
        """The key and the spacing, from the settings, on the first call (user's request 2026-11-26)."""
        if self._ready:
            return
        self._ready = True
        s = get_settings()
        self._key = (s.jupiter_api_key or "").strip() or None
        if self._fixed:
            return
        self.interval = gate_interval(self._key is not None, s.jupiter_rps)
        log.info("Jupiter: %s, one call every %.2f s", "API key on (api.jup.ag)" if self._key else "no key (lite-api)",
                 self.interval)

    async def _slot(self, low: bool = False) -> None:
        """low: a dry-run account's call. It lets every queued real-money call go first (user's request 2026-11-26:
        dulx_dry copies DULX3e like mustafa, and its quotes held mustafa's buys up in this queue)."""
        t0 = time.monotonic()
        self._waiting += 1
        if not low:
            self._urgent += 1
        held = False
        try:
            while True:
                await self._lock.acquire()
                held = True
                if low and self._urgent > 0:
                    self._lock.release()          # a real trade is waiting: step aside
                    held = False
                    await asyncio.sleep(0.05)
                    continue
                wait = self._last + self.interval - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                    if low and self._urgent > 0:  # one came in while we waited for the slot: it takes it
                        self._lock.release()
                        held = False
                        await asyncio.sleep(0)
                        continue
                self._last = time.monotonic()
                break
        finally:
            if held:
                self._lock.release()
            self._waiting -= 1
            if not low:
                self._urgent -= 1
        _took("jup_queue", time.monotonic() - t0)     # waiting for our turn in the shared Jupiter gate

    async def request(self, http: httpx.AsyncClient, method: str, url: str, background: bool = False,
                      retries: int | None = None, low: bool = False, **kw) -> httpx.Response | None:
        """background: price checks and paper (never trades): skipped (None) while a trade is queued or for a while
        after a 429, and never retried, so they can't hold up a buy or sell."""
        if background and (self._waiting or self._lock.locked() or time.monotonic() < self._cool_until):
            return None
        tries = (0 if background else self.retries) if retries is None else retries
        self._setup()
        if self._key:
            if url.startswith(LITE_API):
                url = JUP_API + url[len(LITE_API):]
            kw["headers"] = {**(kw.get("headers") or {}), "x-api-key": self._key}
        r: httpx.Response | None = None
        for attempt in range(tries + 1):
            await self._slot(low)
            r = await http.request(method, url, **kw)
            if r.status_code == 429:
                self._cool_until = time.monotonic() + 15.0
            if r.status_code != 429 or attempt == tries:
                return r
            try:
                pause = min(float(r.headers.get("retry-after") or 0), 10.0)
            except ValueError:
                pause = 0.0
            pause = pause or 1.5 * (attempt + 1)
            log.warning("jupiter 429 on %s, retry %d in %.1fs", url.rsplit("/", 2)[-1], attempt + 1, pause)
            await asyncio.sleep(pause)
        return r  # type: ignore[return-value]


LITE_API, JUP_API = "https://lite-api.jup.ag", "https://api.jup.ag"


def gate_interval(has_key: bool, rps: float | None) -> float:
    """Seconds between Jupiter calls. No key: 1.1 (lite-api). A key: the plan's rate (JUPITER_RPS, else the Free
    plan's 1 a second) with room to spare: limits are counted over a sliding minute and a 429 costs a retry."""
    if not has_key:
        return 1.1
    rps = rps if rps and rps > 0 else 1.0
    return 1.1 / rps if rps <= 2 else 1.0 / (rps * 0.8)


JUPITER = JupiterGate()
_sol_px: tuple[float, float] = (0.0, 0.0)   # (monotonic time, USD per SOL), shared by all accounts
SOL_PRICE_TTL = 60.0        # SOL's price only sizes a buy: a minute old is fine and spares a Jupiter call
RPC_RETRY_WAITS = (0.2, 0.4, 0.8)   # seconds between tries when the RPC says 429 / 503 (1.4 s at most)
PUMP_DECIMALS = 6                 # pump.fun mints (address ends in "pump") are always 6 decimals
_DECIMALS: dict[str, int] = {}   # mint -> decimals (never change), read from the RPC, not Jupiter
STABLES = {"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": 6,   # USDC
           "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCeUBenwNYB": 6}   # USDT
HISTORY_PAGES = 10          # getSignaturesForAddress pages (1000 each) walked back at most


class JupiterExecutor:
    """Quotes real routes. In dry mode stops there; in live mode signs and sends."""

    def __init__(self, s: Settings, live: bool, private_key: str | None = None) -> None:
        self.s = s
        self.mode = "live" if live else "dry"
        self.kp = load_keypair(private_key) if private_key else None
        if live and self.kp is None:
            raise SwapError("live mode needs a private key")
        self.pubkey = str(self.kp.pubkey()) if self.kp else None
        self.rpc_url = s.live_rpc_url or s.solana_rpc_url
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(20.0), headers={"User-Agent": "alpha-scanner/0.1"})
        self._dry_n = 0
        self._tipped: set[str] = set()          # signed transactions carrying a Sender tip
        # the owner's Jupiter order vaults (learned from fills; kept in tracker_cursors by the engine) and the raw
        # tokens per mint that sit in an open order (in a vault, not sold yet): see wallet_sales
        self.order_vaults: set[str] = set()
        self.in_orders: dict[str, int] = {}
        self.sender_url = sender_url(s) if live else None

    async def close(self) -> None:
        await self.http.aclose()

    # ---- plumbing ----------------------------------------------------------
    async def _rpc(self, method: str, params: list[Any]) -> Any:
        # Helius refuses a share of calls (429) when we pass the plan's per-second limit (2026-11-23: a curve buy
        # failed on one refused call). Retry a few times, quickly: a refused call did nothing, so even
        # sendTransaction is safe to resend.
        if method in SEND_METHODS:
            self._may_send(method)
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        for wait in RPC_RETRY_WAITS:
            r = await self.http.post(self.rpc_url, json=payload)
            if r.status_code not in (429, 503):
                break
            log.info("rpc %s: HTTP %s, retrying in %.1fs", method, r.status_code, wait)
            await asyncio.sleep(wait)
        else:
            r = await self.http.post(self.rpc_url, json=payload)
            if r.status_code in (429, 503):
                raise RpcBusy(f"{method}: RPC busy (HTTP {r.status_code}) after {len(RPC_RETRY_WAITS)} retries")
        r.raise_for_status()
        body = r.json()
        if body.get("error"):
            raise SwapError(f"{method}: {body['error'].get('message', body['error'])}"[:250])
        return body.get("result")

    async def _prices(self, mints: list[str]) -> dict[str, Any]:
        r = await JUPITER.request(self.http, "GET", f"{self.s.jupiter_api_url}/price/v3",
                                  params={"ids": ",".join(mints)}, low=self.mode == "dry")
        if r.status_code != 200:
            raise SwapError(f"price API {r.status_code}: {r.text[:120]}")
        data = r.json() or {}
        sol = (data.get(SOL_MINT) or {}).get("usdPrice")
        if sol:
            global _sol_px
            _sol_px = (time.monotonic(), float(sol))
        return data

    async def decimals(self, mint: str) -> int:
        """Token decimals from the RPC (getTokenSupply), cached forever: keeps the Jupiter queue for swaps."""
        if mint not in _DECIMALS:
            # a coin made seconds ago is not "finalized" yet (the RPC default): ask at "confirmed", then "processed"
            err: Exception | None = None
            for commitment in ("confirmed", "processed"):
                try:
                    res = await self._rpc("getTokenSupply", [mint, {"commitment": commitment}])
                    _DECIMALS[mint] = int(((res or {}).get("value") or {})["decimals"])
                    break
                except Exception as e:  # noqa: BLE001
                    err = e
            else:
                # The paid RPC can be out of credits (2026-12-07: Helius "max usage reached", every buy failed on
                # decimals). Decimals are public, read-only data: ask the public RPC once before giving up.
                fallback = self.s.solana_rpc_url
                if fallback and fallback.rstrip("/") != (self.rpc_url or "").rstrip("/"):
                    try:
                        r = await self.http.post(fallback, json={"jsonrpc": "2.0", "id": 1, "method": "getTokenSupply",
                                                                 "params": [mint, {"commitment": "confirmed"}]})
                        r.raise_for_status()
                        _DECIMALS[mint] = int((((r.json() or {}).get("result") or {}).get("value") or {})["decimals"])
                        log.info("decimals of %s from the public RPC (%s)", mint[:8], err)
                        return _DECIMALS[mint]
                    except Exception as e:  # noqa: BLE001
                        log.info("decimals of %s: public RPC failed too (%r)", mint[:8], e)
                if mint.endswith("pump"):
                    return PUMP_DECIMALS      # every pump.fun coin has 6; not cached, the RPC answers once it lands
                raise err or SwapError("token decimals unknown")
        return _DECIMALS[mint]

    async def sol_price(self) -> float:
        """USD per SOL, cached for SOL_PRICE_TTL. Only a real (positive) price is ever served from the cache: the
        unset (0.0, 0.0) once looked fresh whenever time.monotonic() itself was below the TTL (a host or runner
        booted less than a minute ago), and a buy then divided by zero."""
        at, px = _sol_px
        if px > 0 and time.monotonic() - at < SOL_PRICE_TTL:
            return px
        await self._prices([SOL_MINT])
        if _sol_px[1] <= 0:
            raise SwapError("no SOL price")
        return _sol_px[1]

    async def quote(self, input_mint: str, output_mint: str, amount: int,
                    slippage_bps: int | None = None) -> dict[str, Any]:
        r = await JUPITER.request(self.http, "GET", f"{self.s.jupiter_api_url}/swap/v1/quote", low=self.mode == "dry", params={
            "inputMint": input_mint, "outputMint": output_mint, "amount": str(amount),
            "slippageBps": slippage_bps or self.s.live_slippage_bps, "restrictIntermediateTokens": "true",
        })
        if r.status_code != 200:
            raise SwapError(f"no route ({r.status_code}): {r.text[:150]}")
        q = r.json()
        if not q.get("outAmount"):
            raise SwapError("no route")
        return q

    async def sol_balance(self) -> float:
        if not self.pubkey:
            return 0.0
        res = await self._rpc("getBalance", [self.pubkey, {"commitment": "confirmed"}])
        return (res or {}).get("value", 0) / LAMPORTS

    async def token_balance(self, mint: str) -> int:
        try:
            res = await self._rpc("getTokenAccountsByOwner", [self.pubkey, {"mint": mint},
                                                              {"encoding": "jsonParsed", "commitment": "confirmed"}])
        except SwapError as e:
            # a coin made seconds ago the RPC hasn't seen yet: the wallet holds none of it (and after our buy the
            # balance check simply waits for it to show up instead of failing a swap that went through)
            if "could not find mint" in str(e):
                return 0
            raise
        total = 0
        for acc in (res or {}).get("value", []):
            info = acc["account"]["data"]["parsed"]["info"]
            total += int(info["tokenAmount"]["amount"])
        return total

    async def _pump_prices(self, mints: list[str]) -> dict[str, dict[str, float]]:
        """Live prices of pump.fun / PumpSwap coins: on-chain pool / bonding-curve state (app/pool_prices.py)
        first, then PumpPortal's trade stream (app/pump_prices.py); {} when both feeds are off. Asking also keeps
        those coins watched for the next checks."""
        from app import pool_prices, pump_prices

        if not mints:
            return {}
        found: dict[str, float] = {}
        for feed in (pool_prices.POOL, pump_prices.PUMP):
            if feed is None:
                continue
            feed.request(mints)
            for m in mints:
                if m not in found and (s := feed.price_sol(m)):
                    found[m] = s
        if not found:
            return {}
        try:
            sol_usd = await self.sol_price()
        except Exception:
            return {}
        out: dict[str, dict[str, float]] = {}
        for m, s in found.items():
            try:
                out[m] = {"usd": s * sol_usd, "decimals": await self.decimals(m)}
            except Exception:
                continue
        return out

    async def token_prices_fast(self, mints: list[str]) -> dict[str, dict[str, float]]:
        """{mint: {"usd", "decimals"}}: PumpPortal's trade stream first (pump coins), then Jupiter's price API
        (fresher than DexScreener on new pump.fun tokens). Jupiter goes through the shared gate, so use this only
        for positions near a target."""
        out = await self._pump_prices(mints)
        mints = [m for m in mints if m not in out]
        if not mints:
            return out
        r = await JUPITER.request(self.http, "GET", f"{self.s.jupiter_api_url}/price/v3", background=True,
                                  params={"ids": ",".join(mints[:50])}, timeout=8)
        if r is not None and r.status_code == 200:
            for mint, d in (r.json() or {}).items():
                if d and d.get("usdPrice") and d.get("decimals") is not None:
                    out[mint] = {"usd": float(d["usdPrice"]), "decimals": int(d["decimals"])}
        return out

    async def wallet_tokens(self) -> dict[str, int]:
        """{mint: raw balance} of every token this wallet holds (SPL Token and Token-2022)."""
        out: dict[str, int] = {}
        for program in ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"):
            res = await self._rpc("getTokenAccountsByOwner", [self.pubkey, {"programId": program},
                                                              {"encoding": "jsonParsed", "commitment": "confirmed"}])
            for acc in (res or {}).get("value", []):
                info = acc["account"]["data"]["parsed"]["info"]
                amt = int(info["tokenAmount"]["amount"])
                if amt > 0:
                    out[info["mint"]] = out.get(info["mint"], 0) + amt
        return out

    async def token_symbol(self, mint: str) -> str | None:
        try:
            r = await self.http.get(f"https://api.dexscreener.com/tokens/v1/solana/{mint}", timeout=8)
            pairs = r.json() if r.status_code == 200 else []
            for p in pairs if isinstance(pairs, list) else []:
                b = p.get("baseToken") or {}
                if b.get("address") == mint and b.get("symbol"):
                    return str(b["symbol"])[:60]
        except Exception:
            return None
        return None

    async def _history_rpc(self, method: str, params: list[Any]) -> Any:
        """Paced RPC call for history reads (many in a row): waits out 429s instead of failing."""
        for attempt in range(6):
            await asyncio.sleep(0.12)
            try:
                return await self._rpc(method, params)
            except RpcBusy:
                if attempt == 5:
                    raise
                await asyncio.sleep(1.5 * (attempt + 1))
            except httpx.HTTPStatusError as exc:
                raise SwapError(f"{method}: HTTP {exc.response.status_code}") from None
        raise SwapError("unreachable")

    async def sign_transfer(self, to: str, lamports: int) -> tuple[str, str, int | None]:
        """A signed SOL transfer that has NOT been sent: (base64 transaction, signature, last valid block height).
        The caller stores the signature before broadcasting, so a crash or timeout can always be settled later."""
        from solders.hash import Hash
        from solders.message import Message
        from solders.pubkey import Pubkey
        from solders.system_program import TransferParams, transfer
        from solders.transaction import Transaction

        from app.risk import check_transfer

        if self.mode != "live" or self.kp is None:
            raise SwapError("withdrawals need live mode and the wallet key")
        if isinstance(lamports, int) and lamports <= 0:
            raise SwapError("nothing to send")
        check_transfer(lamports, self.s)
        bh = await self._rpc("getLatestBlockhash", [{"commitment": "confirmed"}])
        blockhash = Hash.from_string(bh["value"]["blockhash"])
        last_valid = bh["value"].get("lastValidBlockHeight")
        ix = transfer(TransferParams(from_pubkey=self.kp.pubkey(), to_pubkey=Pubkey.from_string(to),
                                     lamports=lamports))
        tx = Transaction([self.kp], Message.new_with_blockhash([ix], self.kp.pubkey(), blockhash), blockhash)
        return base64.b64encode(bytes(tx)).decode(), str(tx.signatures[0]), (
            int(last_valid) if last_valid is not None else None)

    async def tx_state(self, sig: str, last_valid: int | None) -> str:
        """confirmed | failed | expired (never landed and never can) | pending (may still land: do not resend)."""
        st = await self._rpc("getSignatureStatuses", [[sig], {"searchTransactionHistory": True}])
        v = ((st or {}).get("value") or [None])[0]
        if v:
            if v.get("err"):
                return "failed"
            if v.get("confirmationStatus") in ("confirmed", "finalized"):
                return "confirmed"
            return "pending"
        if last_valid is not None:
            height = await self._rpc("getBlockHeight", [{"commitment": "finalized"}])
            if isinstance(height, int) and height > last_valid:
                # the blockhash expired with no trace of the signature: check once more, history included
                st = await self._rpc("getSignatureStatuses", [[sig], {"searchTransactionHistory": True}])
                if not ((st or {}).get("value") or [None])[0]:
                    return "expired"
        return "pending"

    async def broadcast_transfer(self, raw_b64: str, sig: str, last_valid: int | None,
                                 wait_s: float = 40.0) -> str:
        """Send an already signed transfer and wait: confirmed | failed | pending (outcome unknown). Never raises on a
        send error: the transaction may have reached a node anyway, so the status decides."""
        try:
            await self._rpc("sendTransaction", [raw_b64, {"encoding": "base64", "preflightCommitment": "confirmed"}])
        except Exception as exc:
            log.warning("withdrawal %s: send answered %s; settling by status", sig[:12], str(exc)[:160])
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            await asyncio.sleep(1)
            try:
                state = await self.tx_state(sig, last_valid)
            except Exception:
                continue
            if state in ("confirmed", "failed", "expired"):
                return "failed" if state == "expired" else state
        return "pending"

    async def transfer_sol(self, to: str, lamports: int) -> str:
        """Send SOL from this wallet. Returns the signature once confirmed (kept for scripts; the withdrawal endpoint
        uses sign_transfer / broadcast_transfer so the signature is stored before the send)."""
        raw, sig, last_valid = await self.sign_transfer(to, lamports)
        state = await self.broadcast_transfer(raw, sig, last_valid)
        if state == "confirmed":
            return sig
        if state == "failed":
            raise SwapError(f"transfer {sig} failed on-chain")
        raise SwapError(f"transfer {sig} sent but not confirmed yet: check Solscan before trying again")

    async def token_prices(self, mints: list[str]) -> dict[str, dict[str, float]]:
        """{mint: {"usd", "decimals"}}: PumpPortal's trade stream first (pump coins), then DexScreener (Jupiter
        only once per mint, for decimals)."""
        from app.api.live import jupiter_prices

        out = await self._pump_prices(mints)
        rest = [m for m in mints if m not in out]
        if rest:
            out.update(await jupiter_prices(self.http, rest))
        return out

    async def wallet_sales(self, mints: set[str], since: datetime) -> dict[str, list[dict[str, Any]]]:
        """Every confirmed transaction of this wallet since `since` that lowered its balance of one of `mints`.

        Returns {mint: [{sig, at, tokens_raw (sold, > 0), sol (received, >= 0), usd (stablecoins received)}]}.
        Raises SwapError when the history could not be read completely (nothing must be booked then).
        """
        out: dict[str, list[dict[str, Any]]] = {m: [] for m in mints}
        history = await self._wallet_history(mints, since)
        # a sell-order fill counts only from a wallet the OWNER put that mint into (a deposit the owner signed, in
        # this history): anyone can send the owner dust in a transaction that lists a Jupiter program and moves
        # their own tokens of the mint, which must never be booked as a sale of ours or teach us a "vault"
        deposited = {(to, m) for _, d in history for m, (to, _) in d.get("moved_out", {}).items()}
        vaults = self.order_vaults | {v for _, d in history for m, (v, _) in d.get("order_sales", {}).items()
                                      if (v, m) in deposited}
        vaults |= {d["vault"] for _, d in history if d.get("vault")}
        self.order_vaults |= vaults
        self.in_orders = {}
        for sig, d in history:
            parked = {m for m, (to, _) in d.get("moved_out", {}).items() if to in vaults}
            for m in parked & mints:    # placed in a Jupiter order: not sold until the order fills
                self.in_orders[m] = self.in_orders.get(m, 0) + d["moved_out"][m][1]
            for m, (frm, raw) in d.get("moved_in", {}).items():
                if frm in vaults and m in mints:                 # order cancelled: the tokens came back
                    self.in_orders[m] = self.in_orders.get(m, 0) - raw
            sold = [m for m in mints if d["tokens"].get(m, 0) < 0 and m not in parked]
            for m in sold:              # one tx selling several tokens at once: split what came in evenly
                out[m].append({"sig": sig, "at": d["at"], "tokens_raw": -d["tokens"][m],
                               "sol": max(d["sol"], 0.0) / len(sold), "usd": max(d["usd"], 0.0) / len(sold)})
            filled = [m for m in mints if m in d.get("order_sales", {}) and (d["order_sales"][m][0], m) in deposited]
            for m in filled:            # a keeper filled the owner's sell order: the vault's tokens, our proceeds
                raw = d["order_sales"][m][1]
                out[m].append({"sig": sig, "at": d["at"], "tokens_raw": raw, "order": True,
                               "sol": max(d["sol"], 0.0) / len(filled), "usd": max(d["usd"], 0.0) / len(filled)})
                self.in_orders[m] = self.in_orders.get(m, 0) - raw
        self.in_orders = {m: v for m, v in self.in_orders.items() if v > 0}
        return out

    async def wallet_buys(self, mints: set[str], since: datetime) -> dict[str, list[dict[str, Any]]]:
        """Like wallet_sales, for transactions that raised the balance: {mint: [{sig, at, tokens_raw (bought, > 0),
        sol (spent, >= 0), usd (stablecoins spent)}]}. A plain transfer in shows sol ~0 (the caller skips it)."""
        out: dict[str, list[dict[str, Any]]] = {m: [] for m in mints}
        for sig, d in await self._wallet_history(mints, since):
            got = [m for m in mints if d["tokens"].get(m, 0) > 0]
            for m in got:
                sol = max(-d["sol"], 0.0) + d.get("order_sol", 0.0)     # a Jupiter order fill: what the order paid
                usd = max(-d["usd"], 0.0) + d.get("order_usd", 0.0)
                out[m].append({"sig": sig, "at": d["at"], "tokens_raw": d["tokens"][m],
                               "sol": sol / len(got), "usd": usd / len(got)})
        return out

    async def _wallet_history(self, mints: set[str], since: datetime) -> list[tuple[str, dict[str, Any]]]:
        """(signature, balance changes) of every confirmed transaction of this wallet since `since`."""
        if not self.pubkey or not mints:
            return []
        floor = since.timestamp()
        sigs: list[dict[str, Any]] = []
        before, complete = None, False
        for _ in range(HISTORY_PAGES):
            opts: dict[str, Any] = {"limit": 1000, "commitment": "confirmed"}
            if before:
                opts["before"] = before
            page = await self._history_rpc("getSignaturesForAddress", [self.pubkey, opts]) or []
            for r in page:
                if r.get("blockTime") is not None and r["blockTime"] < floor:
                    complete = True
                    break
                if r.get("err") is None:
                    sigs.append(r)
            if complete or len(page) < 1000:
                complete = True
                break
            before = page[-1]["signature"]
        if not complete:
            raise SwapError("wallet history too long to read")
        cache = self.__dict__.setdefault("_tx_cache", {})
        out: list[tuple[str, dict[str, Any]]] = []
        for r in sigs:
            sig = r["signature"]
            if sig not in cache:
                tx = await self._history_rpc("getTransaction", [sig, {
                    "encoding": "jsonParsed", "commitment": "confirmed", "maxSupportedTransactionVersion": 1}])
                if tx is None:
                    raise SwapError(f"transaction {sig[:12]} not available yet")
                cache[sig] = _tx_deltas(tx, self.pubkey)
                if len(cache) > 5000:
                    cache.pop(next(iter(cache)))
            out.append((sig, cache[sig]))
        return out

    def _may_send(self, what: str) -> None:
        """The last line before anything leaves for the network as a transaction: only a live executor may sign
        and send. A dry executor that got here is a bug, refused loudly (never a silent dry fill)."""
        if self.mode != "live":
            log.critical("dry run tried to %s: refused (dry runs never sign or send)", what)
            raise SwapError(f"dry run: {what} refused (nothing is signed or sent in dry mode)")

    async def _send(self, q: dict[str, Any], expect: Any = None,
                    sim: tuple[int, float] | None = None) -> tuple[str, bool]:
        """Build the swap through Jupiter, check it (tx_guard + simulation), sign and send it.
        `expect`: what we asked for; `sim`: (token balance, SOL balance) before, for the simulation check."""
        from solders.transaction import VersionedTransaction

        txo, tx_bytes, last_valid = await self._build_checked(q, expect)
        self._may_send("sign a Jupiter swap")
        raw = base64.b64encode(bytes(VersionedTransaction(txo.message, [self.kp]))).decode()
        if self.s.live_tx_simulate_jupiter and sim is not None:
            await self._simulate_check(raw, expect, *sim)         # second, independent check
        return await self._send_tx(tx_bytes, last_valid, signed_b64=raw, expect=expect)

    async def rehearse(self, q: dict[str, Any], expect: Any) -> dict[str, Any]:
        """Dry run of the Jupiter path: everything _send does before signing (H1 minimum present, independent
        quote check, Jupiter's swap build, minimum bound to the evaluated quote, tx_guard), then stop. Raises what
        the live path would raise; never signs, never sends. Returns what was checked, for logs and tests."""
        if self.mode == "live":
            raise SwapError("rehearse is for dry runs only")
        txo, _, _ = await self._build_checked(q, expect)
        return {"min_out": expect.min_out, "instructions": len(txo.message.instructions),
                "signatures": 0, "sent": False}

    async def _build_checked(self, q: dict[str, Any], expect: Any) -> tuple[Any, bytes, int | None]:
        """Everything before signing, shared by live sends and dry rehearsals: (validated unsigned transaction,
        its bytes, last valid block height). Raises SwapError / QuoteRefused, nothing signed."""
        from solders.transaction import VersionedTransaction

        if expect is not None and not q.get("otherAmountThreshold"):
            # H1 follow-up: without the quote's own minimum there is nothing to bind the built route to
            raise SwapError("transaction refused: the quote has no minimum output (otherAmountThreshold)")
        await self._quote_check(q, expect)                         # independent prices, before building
        t_build = time.monotonic()
        r = await JUPITER.request(self.http, "POST", f"{self.s.jupiter_api_url}/swap/v1/swap", low=self.mode == "dry", json={
            "quoteResponse": q, "userPublicKey": self.pubkey, "wrapAndUnwrapSol": True,
            "dynamicComputeUnitLimit": True,
            "prioritizationFeeLamports": {"priorityLevelWithMaxLamports": {
                "maxLamports": self.s.live_priority_fee_lamports, "priorityLevel": "veryHigh"}},
        })
        body = r.json() if r.status_code == 200 else {}
        if not body.get("swapTransaction"):
            raise SwapError(f"swap build failed ({r.status_code}): {r.text[:150]}")
        last_valid = body.get("lastValidBlockHeight")
        _took("swap_build", time.monotonic() - t_build)
        tx_bytes = base64.b64decode(body["swapTransaction"])
        try:
            txo = VersionedTransaction.from_bytes(tx_bytes)
        except Exception as exc:
            raise SwapError(f"Jupiter sent no transaction: {exc}") from None
        if expect is not None and expect.min_out is None and q.get("otherAmountThreshold"):
            # H1: the built route must keep the minimum of the quote we evaluated (not one the builder picks)
            expect.min_out = int(q["otherAmountThreshold"])
        await self._guard(txo.message, expect)                    # R1: checked before it is signed
        return txo, tx_bytes, last_valid

    async def _quote_check(self, q: dict[str, Any], expect: Any) -> None:
        """Compare the Jupiter quote with prices that don't come from Jupiter (app/quote_check.py). shadow: the
        verdict is logged in the background and never delays or blocks the trade; enforce: a refusal, or a check
        that cannot run, stops the trade (fail closed)."""
        from app import quote_check

        mode = str(self.s.live_quote_check or "off").lower()
        if expect is None or mode == "off":
            return
        enforce = mode != "shadow"                       # anything but off / shadow enforces (a typo never relaxes)
        # an exit that could not be VERIFIED still goes (LIVE_QUOTE_CHECK_EXIT_FAIL_OPEN); one shown too low never
        exit_open = expect.side == "sell" and bool(getattr(self.s, "live_quote_check_exit_fail_open", True))
        tag = f"{mode} {expect.side} {expect.mint[:8]}"
        chk = quote_check.CHECKER
        if chk is None:
            if enforce and not exit_open:
                raise QuoteRefused("quote check refused: the independent price check is not running")
            if enforce:
                log.warning("quote check %s: the check is not running; exit sent unverified", tag)
            return

        async def run() -> tuple[bool, str, str]:
            try:
                dec = await self.decimals(expect.mint)
                ain, aout = int(q["inAmount"]), int(q["outAmount"])
            except Exception as exc:  # noqa: BLE001
                log.warning("quote check %s: quote unreadable (%s)", tag, type(exc).__name__)
                return False, "unreadable", f"quote unreadable ({type(exc).__name__})"
            if expect.side == "buy":
                amount_in, out = ain / LAMPORTS, aout / 10 ** dec
            else:
                amount_in, out = ain / 10 ** dec, aout / LAMPORTS
            v = await chk.check(expect.side, expect.mint, amount_in, out)
            if not v.ok or v.reasons:
                log.warning("quote check %s: %s [%s] (used %s, missing %s)", tag, v.text(), v.code, v.used,
                            v.dropped)
            return v.ok, v.code, v.text()

        if not enforce:
            t = asyncio.create_task(run())
            _BACKGROUND.add(t)
            t.add_done_callback(_BACKGROUND.discard)
            return
        ok, code, why = await run()
        if ok:
            return
        if exit_open and (code in quote_check.UNVERIFIED or code == "unreadable"):
            log.warning("quote check %s: exit sent unverified (%s)", tag, why)
            return
        raise QuoteRefused(f"quote check refused: {why}")

    def _expect(self, side: str, mint: str, max_in: int, source: str, **kw: Any) -> Any:
        from app.tx_guard import TxExpect

        return TxExpect(side=side, mint=mint, max_in=int(max_in), source=source,
                        max_slippage_bps=int(self.s.live_max_slippage_bps), **kw)

    async def _guard(self, message: Any, expect: Any) -> dict[str, Any]:
        """Validate a transaction message against what we asked for (app/tx_guard.py). Raises SwapError (nothing
        signed, nothing sent) when it does not match or can't be checked."""
        from app.tx_guard import TxLimits, TxRejected, validate

        if expect is None:
            raise SwapError("transaction refused: nothing to check it against")
        if getattr(message, "address_table_lookups", None):
            await self._load_alts(type("T", (), {"message": message})())
        try:
            return validate(message, self.pubkey, expect, TxLimits.from_settings(self.s),
                            lambda t: [str(a) for a in _ALTS[t]] if t in _ALTS else None)
        except TxRejected as exc:
            log.error("transaction from %s for %s refused before signing: %s", expect.source, expect.mint[:8], exc)
            raise SwapError(f"transaction refused: {exc}") from None
        except Exception as exc:          # anything the check could not read is refused too (fail closed)
            log.error("transaction from %s for %s could not be checked: %r", expect.source, expect.mint[:8], exc)
            raise SwapError("transaction refused: it could not be checked") from None

    async def _simulate_check(self, raw_b64: str, expect: Any, tok0: int, sol0: float) -> None:
        """Simulate the signed swap and check the wallet's balance changes: a buy may cost at most the amount we set
        (plus fees and new token accounts) and must bring tokens; a sell may sell at most what we asked and must
        bring SOL. Raises (fail closed) when the simulation can't be read."""
        try:
            tok_after, lam_after, err = await self._simulate_buy(raw_b64, expect.mint)
        except Exception as exc:
            raise SwapError(f"simulation unavailable: {str(exc)[:120]}") from None
        if err:
            if _is_slippage(err):
                raise SlippageError("price moved past the slippage limit (simulation)")
            raise SwapError(f"simulation error: {str(err)[:200]}")
        sol_delta = lam_after - int(round(sol0 * LAMPORTS))
        fees = int(self.s.live_tx_max_priority_fee_sol * LAMPORTS) + 4 * 2_100_000 + 50_000
        floor = expect.min_out
        if expect.side == "buy":
            if tok_after - tok0 <= 0:
                raise SwapError("simulation: the buy brings no tokens")
            if floor is not None and tok_after - tok0 < floor:
                raise SwapError(f"simulation: the buy brings {tok_after - tok0} tokens, below the minimum {floor}")
            if -sol_delta > expect.max_in + fees:
                raise SwapError(f"simulation: the buy costs {-sol_delta} lamports, more than {expect.max_in} + fees")
        else:
            if tok0 - tok_after > expect.max_in:
                raise SwapError("simulation: sells more tokens than asked")
            if sol_delta <= -fees:
                raise SwapError("simulation: the sell brings no SOL")
            if floor is not None and sol_delta + fees < floor:
                raise SwapError(f"simulation: the sell brings {sol_delta} lamports, below the minimum {floor} - fees")

    async def _local_tx(self, mint: str, action: str, amount: int, slip_bps: int) -> tuple[bytes, str] | None:
        """Our own pump.fun curve buy (`amount` lamports) or sell (`amount` raw tokens), signed, with the Sender tip
        when Sender is on (app/pump_tx.py). None: not for this coin (graduated, not SOL-paired, failed before):
        the caller asks PumpPortal."""
        if (not self.s.live_local_pump_tx or not mint.endswith("pump") or not getattr(self, "kp", None)
                or time.monotonic() - _LOCAL_BAD.get(mint, -1e9) < LOCAL_BAD_SECONDS):
            return None
        from app import pump_tx

        t1 = time.monotonic()
        try:
            curve, program, blockhash = await pump_tx.read(self._rpc, mint)
            tip = int(self.s.live_sender_tip_sol * LAMPORTS) if self.sender_url else 0
            build = pump_tx.build_buy if action == "buy" else pump_tx.build_sell
            raw, b64, _ = build(self.kp, mint, curve, program, amount, slip_bps,
                                self.s.live_direct_priority_fee_sol, blockhash, tip)
        except pump_tx.NotHere as exc:
            log.debug("local %s %s: %s", action, mint[:8], exc)
            return None
        except Exception as exc:
            log.info("local %s %s not built: %s", action, mint[:8], str(exc)[:160])
            return None
        from solders.transaction import VersionedTransaction

        try:
            exp = (self._expect("buy", mint, amount * (10_000 + slip_bps) // 10_000 + 1, "local",
                                fee_ref_lamports=amount) if action == "buy"
                   else self._expect("sell", mint, amount, "local"))
            await self._guard(VersionedTransaction.from_bytes(raw).message, exp)
        except SwapError as exc:
            _LOCAL_BAD[mint] = time.monotonic()
            log.error("local %s %s refused by the transaction check: %s", action, mint[:8], exc)
            return None
        if tip:
            self._tipped.add(b64)
        _took("local_build", time.monotonic() - t1)
        return raw, b64

    def _local_refused(self, mint: str, action: str, raw_b64: str, err: Any) -> None:
        """Our own transaction failed its simulation (not a price move): PumpPortal for this coin for a while."""
        _LOCAL_BAD[mint] = time.monotonic()
        self._tipped.discard(raw_b64)
        log.warning("local %s %s refused in simulation (%s): PumpPortal for this coin", action, mint[:8],
                    str(err)[:200])

    async def _load_alts(self, txo: Any) -> None:
        """Read the lookup tables a transaction uses, once each (cached for good)."""
        from solders.address_lookup_table_account import AddressLookupTable

        for lk in getattr(txo.message, "address_table_lookups", None) or []:
            key = str(lk.account_key)
            if key in _ALTS:
                continue
            try:
                res = await self._rpc("getAccountInfo", [key, {"encoding": "base64", "commitment": "confirmed"}])
                data = base64.b64decode(((res or {}).get("value") or {})["data"][0])
                _ALTS[key] = list(AddressLookupTable.deserialize(data).addresses)
            except Exception as exc:
                log.info("lookup table %s not read: %s", key[:8], str(exc)[:120])

    async def _sign_direct(self, tx_bytes: bytes, txo: Any, expect: Any = None) -> str:
        """Sign a PumpPortal transaction once it passed the transaction check; with Helius Sender on, with its tip
        added (sent through Sender then). A transaction that fails the check is never signed (DirectUnavailable:
        the caller uses another route)."""
        from solders.transaction import VersionedTransaction

        try:
            await self._guard(txo.message, expect)
        except SwapError as exc:
            raise DirectUnavailable(str(exc)) from None
        if self.sender_url:
            await self._load_alts(txo)
            raw = with_tip(tx_bytes, self.kp, int(self.s.live_sender_tip_sol * LAMPORTS))
            if raw is not None:
                self._tipped.add(raw)
                return raw
        return base64.b64encode(bytes(VersionedTransaction(txo.message, [self.kp]))).decode()

    def _warm_sender(self) -> None:
        """Open (or keep open) the connection to Sender while the transaction is being built: no TLS handshake on
        the send itself. Fire and forget."""
        if not self.sender_url or time.monotonic() - getattr(self, "_warmed", 0.0) < 3.0:
            return
        self._warmed = time.monotonic()
        ping = self.sender_url.split("/fast")[0] + "/ping"

        async def go():
            try:
                await self.http.get(ping, timeout=5)
            except Exception:
                pass

        asyncio.ensure_future(go())

    async def _send_sender(self, raw: str) -> str | None:
        """One send through Helius Sender; None when it refused (the plain RPC send still goes)."""
        self._may_send("sender sendTransaction")
        try:
            r = await self.http.post(self.sender_url, timeout=5, json={
                "jsonrpc": "2.0", "id": 1, "method": "sendTransaction",
                "params": [raw, {"encoding": "base64", "skipPreflight": True, "maxRetries": 0}]})
            body = r.json()
            if body.get("error"):
                log.info("sender: %s", str(body["error"])[:160])
                return None
            return body.get("result")
        except Exception as exc:
            log.info("sender: %s", str(exc)[:120])
            return None

    async def _send_tx(self, tx_bytes: bytes, last_valid: int | None = None,
                       signed_b64: str | None = None, expect: Any = None) -> tuple[str, bool]:
        """Sign an unsigned swap transaction and get it on-chain (see _send). `signed_b64`: already signed and
        simulated by the caller, so the first send skips the preflight. `expect`: what was asked for; the exact
        transaction that goes out is checked against it once more (none given: refused)."""
        from solders.transaction import VersionedTransaction

        tx = VersionedTransaction.from_bytes(tx_bytes)
        outgoing = VersionedTransaction.from_bytes(base64.b64decode(signed_b64)) if signed_b64 else tx
        if expect is not None and expect.side == "sell" and expect.source != "local" and expect.min_out is None:
            raise SwapError("transaction refused: a sell built by a provider has no expected minimum output (H1)")
        await self._guard(outgoing.message, expect)
        self._may_send("send a swap")
        raw = signed_b64 or base64.b64encode(bytes(VersionedTransaction(tx.message, [self.kp]))).decode()
        # First send with preflight (a doomed swap fails here, not on-chain). Then re-broadcast the same signed
        # transaction every ~2 s until it confirms or its blockhash expires: under load, nodes drop transactions
        # and a single send often never lands.
        t_send = time.monotonic()
        via_sender = raw in self._tipped
        self._tipped.discard(raw)
        sender = asyncio.ensure_future(self._send_sender(raw)) if via_sender else None
        try:
            sig = await self._rpc("sendTransaction", [raw, {
                "encoding": "base64", "skipPreflight": bool(signed_b64), "maxRetries": 0,
                "preflightCommitment": "confirmed"}])
        except Exception as exc:
            if sender is not None and await sender:
                # the RPC refused it but Sender took it: it may land, so the status poll decides, as for any send
                sig = str(VersionedTransaction.from_bytes(base64.b64decode(raw)).signatures[0])
            elif isinstance(exc, SwapError) and _is_slippage(exc):
                raise SlippageError("price moved past the slippage limit (simulation)") from exc
            else:
                raise
        if sender is not None:
            _took("sender", 1.0)                      # sent through Sender too (its answer is not waited for)
        t_sent = time.monotonic()
        _took("send", t_sent - t_send)                # includes the RPC's preflight simulation
        deadline = time.monotonic() + 90
        n = 0
        while time.monotonic() < deadline:
            await asyncio.sleep(0.5)        # was 2 s: the confirmation is seen up to 1.5 s sooner
            n += 1
            st = ((await self._rpc("getSignatureStatuses", [[sig]])) or {}).get("value", [None])[0]
            if st:
                if st.get("err"):
                    if _is_slippage(st["err"]):
                        raise SlippageError("price moved past the slippage limit (on-chain, fee only)")
                    raise SwapError(f"transaction failed: {st['err']}"[:250])
                if st.get("confirmationStatus") in ("confirmed", "finalized"):
                    _took("confirm", time.monotonic() - t_sent)
                    return sig, True
                continue        # processed: landed, waiting for confirmation; no need to resend
            if n % 2:
                continue                    # re-broadcast / expiry check every ~1 s (was 2 s: lands sooner)
            if last_valid and n % 12 == 0:
                height = await self._rpc("getBlockHeight", [{"commitment": "confirmed"}])
                if isinstance(height, int) and height > last_valid:
                    raise Dropped(f"{sig[:12]}… expired without landing")
            elif not last_valid and n % 12 == 0:      # PumpPortal gives no last valid height: ask about the blockhash
                valid = await self._rpc("isBlockhashValid", [str(tx.message.recent_blockhash),
                                                             {"commitment": "processed"}])
                if isinstance(valid, dict) and valid.get("value") is False:
                    raise Dropped(f"{sig[:12]}… expired without landing")
            if via_sender:
                await self._send_sender(raw)
            try:
                await self._rpc("sendTransaction", [raw, {"encoding": "base64", "skipPreflight": True,
                                                          "maxRetries": 0}])
            except Exception as exc:   # a failed re-broadcast is harmless: the next one or the status poll decides
                log.debug("re-broadcast %s: %s", sig[:12], exc)
        return sig, False   # unknown after 90 s: the caller checks balances

    # ---- trades ------------------------------------------------------------
    def _wider(self, bps: int) -> int:
        return min(int(bps * 1.6), self.s.live_max_slippage_bps)

    async def buy(self, mint: str, usd: float, max_price: float | None = None,
                  slippage_bps: int | None = None) -> Fill:
        from app.risk import check_buy

        bps = slippage_bps or self.s.live_slippage_bps
        check_buy(usd, max_price, bps, self.s)          # last check before anything is built or signed
        timing: dict[str, float] = {}
        token = _TIMING.set(timing)
        t_start = time.monotonic()
        try:
            return await self._buy_attempts(mint, usd, max_price, bps, timing, t_start)
        finally:
            _TIMING.reset(token)

    async def _buy_attempts(self, mint: str, usd: float, max_price: float | None, bps: int,
                            timing: dict[str, float], t_start: float) -> Fill:
        direct = self.s.live_direct_pump_buys and mint.endswith("pump")
        for attempt in range(3):   # nothing is spent when a swap is dropped or hits slippage: try again, fresh quote
            try:
                f = None
                q0 = None
                if direct:
                    # best route: Jupiter quotes while PumpPortal builds and simulates; the better one is sent
                    rival = (asyncio.ensure_future(self._jup_buy_quote(mint, usd, bps))
                             if self.s.live_best_route and not _FAST.get() else None)
                    try:
                        f = await self._buy_direct(mint, usd, max_price, bps, rival=rival)
                        timing["route"] = "local" if timing.get("local") else "pumpportal"
                    except JupiterBetter as exc:
                        log.info("buy %s: Jupiter gives %.2f%% more tokens after fees; buying there",
                                 mint[:8], exc.edge * 100)
                        q0 = exc.quote
                    except DirectUnavailable as exc:
                        log.info("buy %s: direct route unavailable (%s); using Jupiter", mint[:8], exc)
                        direct = False
                    finally:
                        if rival is not None and not rival.done():
                            rival.cancel()
                if f is None:
                    f = await (self._buy_once(mint, usd, max_price, bps, q0=q0) if q0 is not None
                               else self._buy_once(mint, usd, max_price, bps))
                    timing["route"] = "jupiter"
                timing["attempts"] = attempt + 1
                timing["executor_total"] = round(time.monotonic() - t_start, 2)
                f.timing = dict(timing)
                return f
            except Dropped as exc:
                if attempt == 2:
                    raise
                if isinstance(exc, SlippageError):
                    bps = self._wider(bps)
                log.warning("buy %s: %s; retrying with a fresh quote (slippage %.0f%%)", mint[:8], exc, bps / 100)
        raise SwapError("unreachable")

    async def _simulate_buy(self, raw_b64: str, mint: str) -> tuple[int, int, Any]:
        """Simulate a signed buy: (tokens it would bring, lamports it would cost, error). Reads both token programs'
        accounts, since newer pump.fun mints are Token-2022."""
        from app.solana_pda import TOKEN_PROGRAM, associated_token_address

        atas = [associated_token_address(self.pubkey, mint, TOKEN_PROGRAM),
                associated_token_address(self.pubkey, mint, TOKEN_2022_PROGRAM)]
        res = await self._rpc("simulateTransaction", [raw_b64, {
            "encoding": "base64", "commitment": "processed", "sigVerify": False,
            "accounts": {"encoding": "jsonParsed", "addresses": [self.pubkey, *atas]}}])
        v = (res or {}).get("value") or {}
        accs = v.get("accounts") or [None, None, None]
        tokens = 0
        for acc in accs[1:]:
            try:
                tokens = max(tokens, int(acc["data"]["parsed"]["info"]["tokenAmount"]["amount"]))
            except Exception:
                pass
        lamports_after = int((accs[0] or {}).get("lamports") or 0)
        return tokens, lamports_after, v.get("err")

    async def _jup_buy_quote(self, mint: str, usd: float, bps: int) -> dict[str, Any]:
        px = await self.sol_price()
        return await self.quote(SOL_MINT, mint, int(usd / px * LAMPORTS), bps)

    async def _rival_edge_buy(self, rival, got: int, spent: float, tok0: int) -> tuple[float, dict] | None:
        """Jupiter's edge over the simulated PumpPortal buy, waiting a little for its quote (speed first)."""
        try:
            q = await asyncio.wait_for(asyncio.shield(rival), timeout=self.s.live_best_route_wait_seconds)
        except Exception:
            return None
        if not q or not q.get("outAmount") or not q.get("inAmount"):
            return None
        jup_sol = (int(q["inAmount"]) / LAMPORTS + self.s.live_jupiter_fee_estimate_sol
                   + (ATA_RENT_SOL if not tok0 else 0.0))
        return route_edge_buy(got, spent, int(q["outAmount"]), jup_sol), q

    async def _buy_direct(self, mint: str, usd: float, max_price: float | None, bps: int,
                          rival=None) -> Fill:
        """Buy a pump.fun / PumpSwap token through PumpPortal's transaction API: no Jupiter queue. The signed
        transaction is simulated first, which gives the exact tokens and SOL for the chase check (and replaces the
        preflight). Anything that fails before sending raises DirectUnavailable (the caller uses Jupiter)."""
        from solders.transaction import VersionedTransaction

        if self.mode == "dry" and not getattr(self, "kp", None):
            return await self._dry_curve_buy(mint, usd, max_price)
        if not getattr(self, "kp", None) or not self.pubkey:
            raise DirectUnavailable("no wallet key (dry run)")
        if time.monotonic() - _NO_DIRECT.get(mint, -1e9) < NO_DIRECT_SECONDS:
            raise DirectUnavailable("PumpPortal can't trade this token (seen earlier)")
        before = asyncio.ensure_future(asyncio.gather(self.token_balance(mint), self.sol_balance()))
        self._warm_sender()
        try:
            t0 = time.monotonic()
            px = await self.sol_price()
            _took("sol_price", time.monotonic() - t0)
            lamports = int(usd / px * LAMPORTS)
            slip = bps
            if max_price:       # the price we may pay is checked on the simulation below; cap the slippage too
                slip = max(min(bps, int(self.s.live_direct_slippage_cap_pct * 100)), 100)
            tok0 = sol0 = None
            sent_expect: list[Any] = [None]

            async def simulate(raw_b64: str):
                nonlocal tok0, sol0
                if tok0 is None:
                    t1 = time.monotonic()
                    tok0, sol0 = await before
                    _took("balances", time.monotonic() - t1)
                t1 = time.monotonic()
                try:
                    res = await self._simulate_buy(raw_b64, mint)
                except Exception as exc:
                    raise DirectUnavailable(f"simulation failed: {exc}") from exc
                _took("simulate", time.monotonic() - t1)
                return res

            async def build_and_simulate(slip_bps: int, amount: int | None = None):
                want_in = amount or lamports
                sent_expect[0] = None
                local = await self._local_tx(mint, "buy", want_in, slip_bps)
                if local is not None:
                    res = await simulate(local[1])
                    if not res[2] or _pump_slippage(res[2]):
                        _took("local", 1)
                        sent_expect[0] = self._expect("buy", mint, want_in * (10_000 + slip_bps) // 10_000 + 1,
                                                      "local", fee_ref_lamports=want_in)
                        return _Built(local[0]), local[1], res
                    self._local_refused(mint, "buy", local[1], res[2])
                t1 = time.monotonic()
                try:
                    resp = await self.http.post(PUMPPORTAL_TRADE, data={
                        "publicKey": self.pubkey, "action": "buy", "mint": mint,
                        "amount": f"{(amount or lamports) / LAMPORTS:.9f}", "denominatedInSol": "true",
                        "slippage": f"{slip_bps / 100:.2f}",
                        "priorityFee": f"{self.s.live_direct_priority_fee_sol:.6f}", "pool": "auto"}, timeout=8)
                except Exception as exc:
                    raise DirectUnavailable(f"PumpPortal: {exc}") from exc
                _took("direct_build", time.monotonic() - t1)
                ctype = resp.headers.get("content-type", "")
                if resp.status_code != 200 or not resp.content or ctype.startswith(("application/json", "text")):
                    _NO_DIRECT[mint] = time.monotonic()         # e.g. a pool PumpPortal doesn't support
                    raise DirectUnavailable(f"PumpPortal {resp.status_code}: {resp.text[:150]}")
                try:
                    txo = VersionedTransaction.from_bytes(resp.content)
                except Exception as exc:
                    raise DirectUnavailable(f"PumpPortal sent no transaction: {exc}") from exc
                exp = self._expect("buy", mint, want_in * (10_000 + slip_bps) // 10_000 + 1, "pumpportal",
                                   fee_ref_lamports=want_in)
                raw_b64 = await self._sign_direct(resp.content, txo, exp)
                sent_expect[0] = exp
                return resp, raw_b64, await simulate(raw_b64)

            r, raw, (tok_after, lam_after, err) = await build_and_simulate(slip)
            if err and "6004" in str(err):
                # PumpPortal misprices some PumpSwap pools (its own slippage check fails): build once more with a
                # wider limit; what we really get is read from the simulation and checked against the chase limit
                slip = max(slip, int(self.s.live_direct_retry_slippage_pct * 100))
                r, raw, (tok_after, lam_after, err) = await build_and_simulate(slip)
                _took("direct_retry", 1)
            if err:     # nothing was sent: Jupiter tries it
                if "6063" in str(err):                   # pump.fun coin quoted in another token: not for PumpPortal
                    _NO_DIRECT[mint] = time.monotonic()
                raise DirectUnavailable(f"simulation error: {err}")
            got = tok_after - tok0
            spent = sol0 - lam_after / LAMPORTS
            if got <= 0 or spent <= 0:
                raise DirectUnavailable("simulation shows no tokens")
            # PumpPortal buys a fixed number of tokens with "max SOL = amount + slippage": on pools it misprices the
            # simulation spends up to that much more (+33% seen). Ask again for less until it costs what we set.
            want = lamports / LAMPORTS
            amount = lamports
            for _ in range(2):
                if spent <= want * (1 + self.s.live_direct_max_overspend_pct / 100):
                    break
                amount = int(amount * want / spent * 0.995)
                r, raw, (tok_after, lam_after, err) = await build_and_simulate(slip, amount)
                _took("direct_resize", 1)
                if err:
                    raise DirectUnavailable(f"simulation error after resizing: {err}")
                got, spent = tok_after - tok0, sol0 - lam_after / LAMPORTS
            if spent > want * (1 + self.s.live_direct_max_overspend_pct / 100) or got <= 0:
                raise DirectUnavailable(f"PumpPortal would spend {spent:.4f} SOL for {want:.4f}")
            if max_price:
                decimals = await self.decimals(mint)
                pay = spent * px / (got / 10 ** decimals)
                if pay > max_price:
                    raise ChaseError(pay, max_price)
            if rival is not None:
                # `spent` is all-in (simulated: PumpPortal's 0.5% fee, priority fee, rent); Jupiter's quote gets its
                # network fee and, on a first buy, the same rent added before comparing
                res = await self._rival_edge_buy(rival, got, spent, tok0)
                if res is not None:
                    edge, q = res
                    _took("route_edge_pct", round(edge * 100, 2))
                    if edge * 100 > self.s.live_best_route_margin_pct:
                        raise JupiterBetter(q, edge)
            if self.mode == "dry":
                self._dry_n += 1
                return Fill(f"dry-direct-{self._dry_n}", spent, got, px)
        finally:
            if not before.done():
                before.cancel()
        sig, ok = await self._send_tx(r.content, signed_b64=raw, expect=sent_expect[0])
        t0 = time.monotonic()
        got = 0
        for _ in range(8):
            await asyncio.sleep(0.4)
            got = await self.token_balance(mint) - tok0
            if got > 0:
                break
        sol1 = await self.sol_balance()
        _took("after_confirm", time.monotonic() - t0)
        if got <= 0:
            raise SwapError(f"buy {sig} {'not confirmed' if not ok else 'returned no tokens'}")
        return Fill(sig, max(sol0 - sol1, 0.0), got, px)

    async def curve_security(self, mint: str) -> tuple[float | None, dict[str, Any] | None]:
        """(share the 10 biggest holders own, %, without the bonding curve; RugCheck's report) for a curve coin's
        alert. Never raises: a part that fails or is slow is left out."""
        from app import pump_tx

        async def top10() -> float | None:
            res = await self._rpc("getTokenLargestAccounts", [mint, {"commitment": "confirmed"}])
            bc = pump_tx.curve_address(mint)
            skip = {pump_tx.ata(bc, mint, prog) for prog in (pump_tx.TOKEN_PROGRAM, pump_tx.TOKEN_2022_PROGRAM)}
            held = [float(a.get("uiAmount") or 0) for a in (res or {}).get("value") or []
                    if a.get("address") not in skip]
            return sum(sorted(held, reverse=True)[:10]) / 1e9 * 100      # pump.fun coins: 1B supply

        async def rug() -> dict[str, Any] | None:
            key = self.s.rugcheck_api_key
            r = await self.http.get(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report",
                                    headers={"X-API-KEY": key} if key else None, timeout=5.0)
            return r.json() if r.status_code == 200 else None

        got = await asyncio.gather(asyncio.wait_for(top10(), 6.0), asyncio.wait_for(rug(), 6.0),
                                   return_exceptions=True)
        a, b = (None if isinstance(x, BaseException) else x for x in got)
        return a, b if isinstance(b, dict) else None

    async def _dry_curve(self, mint: str) -> Any:
        """The coin's pump.fun bonding curve while it trades there (SOL-paired), else None."""
        from app import pump_tx

        if not mint.endswith("pump"):
            return None
        try:
            curve, _, _ = await pump_tx.read(self._rpc, mint)
            pump_tx.check(curve)
        except Exception as exc:
            log.debug("dry curve %s: %s", mint[:8], exc)
            return None
        return curve

    async def _dry_curve_buy(self, mint: str, usd: float, max_price: float | None) -> Fill:
        """A dry-run account (no key) buying a coin still on the bonding curve: priced from the curve itself, as
        the live accounts' own transaction is. Jupiter often has no route for a coin seconds old, so dry runs
        missed the very curve buys the live accounts made (WIKI, 2026-11-25). Graduated: DirectUnavailable."""
        from app import pump_tx

        curve = await self._dry_curve(mint)
        if curve is None:
            raise DirectUnavailable("dry run: not on the bonding curve")
        px = await self.sol_price()
        lamports = int(usd / px * LAMPORTS)
        got = pump_tx.tokens_for_sol(curve, lamports)
        if got <= 0:
            raise DirectUnavailable("dry run: the curve gives no tokens")
        # what a live buy pays on top: the priority fee and, on a first buy, the token account's rent
        spent = lamports / LAMPORTS + self.s.live_direct_priority_fee_sol + ATA_RENT_SOL
        if max_price:
            pay = spent * px / (got / 10 ** await self.decimals(mint))
            if pay > max_price:
                raise ChaseError(pay, max_price)
        _took("local", 1)
        self._dry_n += 1
        return Fill(f"dry-direct-{self._dry_n}", spent, got, px)

    async def _buy_once(self, mint: str, usd: float, max_price: float | None = None,
                        bps: int | None = None, q0: dict[str, Any] | None = None) -> Fill:
        # Speed: the wallet's balances and the token's decimals are read from the RPC while Jupiter quotes;
        # only the quote and the swap go through the (shared, spaced) Jupiter queue.
        live = self.mode != "dry"
        before = asyncio.ensure_future(asyncio.gather(self.token_balance(mint), self.sol_balance())) if live else None
        dec = asyncio.ensure_future(self.decimals(mint)) if max_price else None
        try:
            t0 = time.monotonic()
            px = await self.sol_price()
            _took("sol_price", time.monotonic() - t0)
            lamports = int(usd / px * LAMPORTS)
            t0 = time.monotonic()
            q = q0 or await self.quote(SOL_MINT, mint, lamports, bps)   # q0: the quote that won the best-route check
            _took("quote", time.monotonic() - t0)
            if dec is not None:
                try:
                    decimals = await dec
                except Exception:
                    raise SwapError("token decimals unknown") from None
                # price we would actually pay per token, from the live quote (includes price impact)
                pay = usd / (int(q["outAmount"]) / 10 ** decimals)
                if pay > max_price:
                    raise ChaseError(pay, max_price)
                # the slippage allowed on top of the quote must not carry the fill past the chase limit either
                # (2026-11-21: a 30% limit with 25% slippage filled up to ~1.6x the leader's price)
                room = int((max_price / pay - 1) * 10_000)
                if room < (bps or 0):
                    q = await self.quote(SOL_MINT, mint, lamports, max(room, 100))
                    pay = usd / (int(q["outAmount"]) / 10 ** decimals)
                    if pay > max_price:
                        raise ChaseError(pay, max_price)
            if not live:
                if self.s.live_dry_rehearse_jupiter and self.pubkey:
                    # the live path up to signing: quote check, swap build, H1 binding, tx_guard (raises as live)
                    await self.rehearse(q, self._expect("buy", mint, int(lamports * 1.02) + 1, "jupiter"))
                self._dry_n += 1
                return Fill(f"dry-{self._dry_n}", lamports / LAMPORTS, int(q["outAmount"]), px)
            t0 = time.monotonic()
            tok0, sol0 = await before
            _took("balances", time.monotonic() - t0)
        finally:
            for t in (before, dec):
                if t is not None and not t.done():
                    t.cancel()
        # the quote may come from the best-route race (its own SOL price): within 2% of our amount
        sig, ok = await self._send(q, self._expect("buy", mint, int(lamports * 1.02) + 1, "jupiter"),
                                   sim=(tok0, sol0))
        t0 = time.monotonic()
        got = 0
        for _ in range(8):            # the RPC shows the new balance a moment after confirmation
            await asyncio.sleep(0.4)
            got = await self.token_balance(mint) - tok0
            if got > 0:
                break
        sol1 = await self.sol_balance()
        _took("after_confirm", time.monotonic() - t0)
        if got <= 0:
            raise SwapError(f"buy {sig} {'not confirmed' if not ok else 'returned no tokens'}")
        return Fill(sig, max(sol0 - sol1, 0.0), got, px)

    async def sell(self, mint: str, tokens_raw: int) -> Fill:
        from app.risk import check_sell

        check_sell(tokens_raw)
        bps = self.s.live_slippage_bps
        for attempt in range(4):   # a dropped sell sold nothing: try again (fresh quote) rather than stay stuck
            try:
                return await self._sell_once(mint, tokens_raw, bps)
            except Dropped as exc:
                if attempt == 3:
                    raise
                if isinstance(exc, SlippageError):
                    bps = self._wider(bps)
                log.warning("sell %s: %s; retrying with a fresh quote (slippage %.0f%%)", mint[:8], exc, bps / 100)
        raise SwapError("unreachable")

    async def _sell_direct_offer(self, mint: str, amount: int, held: int, bps: int | None,
                                 sol0: float) -> tuple[bytes, str, float, Any]:
        """Build a PumpPortal sell of `amount` raw tokens and simulate it: (unsigned tx, signed base64, SOL it
        would bring in, all fees included). Raises DirectUnavailable when it can't (nothing is sent)."""
        from solders.transaction import VersionedTransaction

        self._warm_sender()
        slip = bps or self.s.live_slippage_bps
        local = await self._local_tx(mint, "sell", amount, slip)
        if local is not None:
            try:
                tok_after, lam_after, err = await self._simulate_buy(local[1], mint)
            except Exception as exc:
                raise DirectUnavailable(f"simulation failed: {exc}") from exc
            if not err and held - tok_after >= amount * 0.99 and lam_after / LAMPORTS - sol0 > 0:
                _took("local", 1)
                return local[0], local[1], lam_after / LAMPORTS - sol0, self._expect("sell", mint, amount, "local")
            if err and _pump_slippage(err):
                self._tipped.discard(local[1])
                raise DirectUnavailable(f"simulation error: {err}")
            self._local_refused(mint, "sell", local[1], err or "sold less than asked")
        decimals = await self.decimals(mint)
        try:
            resp = await self.http.post(PUMPPORTAL_TRADE, data={
                "publicKey": self.pubkey, "action": "sell", "mint": mint,
                "amount": f"{amount / 10 ** decimals:.{decimals}f}", "denominatedInSol": "false",
                "slippage": f"{(bps or self.s.live_slippage_bps) / 100:.2f}",
                "priorityFee": f"{self.s.live_direct_priority_fee_sol:.6f}", "pool": "auto"}, timeout=8)
        except Exception as exc:
            raise DirectUnavailable(f"PumpPortal: {exc}") from exc
        ctype = resp.headers.get("content-type", "")
        if resp.status_code != 200 or not resp.content or ctype.startswith(("application/json", "text")):
            raise DirectUnavailable(f"PumpPortal {resp.status_code}: {resp.text[:150]}")
        try:
            txo = VersionedTransaction.from_bytes(resp.content)
        except Exception as exc:
            raise DirectUnavailable(f"PumpPortal sent no transaction: {exc}") from exc
        exp = self._expect("sell", mint, amount, "pumpportal")
        raw = await self._sign_direct(resp.content, txo, exp)
        try:
            tok_after, lam_after, err = await self._simulate_buy(raw, mint)
        except Exception as exc:
            raise DirectUnavailable(f"simulation failed: {exc}") from exc
        if err:
            raise DirectUnavailable(f"simulation error: {err}")
        if held - tok_after < amount * 0.99:          # it would not sell what we asked (rounding aside)
            raise DirectUnavailable(f"simulation sells {held - tok_after} of {amount}")
        sol_out = lam_after / LAMPORTS - sol0
        if sol_out <= 0:                              # e.g. paid out as wrapped SOL: let Jupiter do it
            raise DirectUnavailable("simulation brings no SOL")
        # H1: the transaction's own minimum SOL out must not be far below what it brings now (the slippage we
        # asked for, then 10 % more for fees and rounding); checked again on the exact transaction before it is sent
        slip_bps = bps or self.s.live_slippage_bps
        exp.min_out = int(sol_out * LAMPORTS * (10_000 - slip_bps) / 10_000 * 0.9)
        try:
            await self._guard(txo.message, exp)
        except SwapError as exc:
            raise DirectUnavailable(str(exc)) from None
        return resp.content, raw, sol_out, exp

    async def _sell_once(self, mint: str, tokens_raw: int, bps: int | None = None) -> Fill:
        px = await self.sol_price()
        if self.mode == "dry":
            curve = await self._dry_curve(mint) if not getattr(self, "kp", None) else None
            if curve is not None:      # still on the curve: sold there, as a live account's own transaction does
                from app import pump_tx

                self._dry_n += 1
                sol = pump_tx.sol_for_tokens(curve, tokens_raw) / LAMPORTS - self.s.live_direct_priority_fee_sol
                return Fill(f"dry-direct-{self._dry_n}", max(sol, 0.0), tokens_raw, px)
            q = await self.quote(mint, SOL_MINT, tokens_raw, bps)
            if self.s.live_dry_rehearse_jupiter and self.pubkey:
                await self.rehearse(q, self._expect("sell", mint, tokens_raw, "jupiter", in_amount=tokens_raw))
            self._dry_n += 1
            return Fill(f"dry-{self._dry_n}", int(q["outAmount"]) / LAMPORTS, tokens_raw, px)
        held = await self.token_balance(mint)
        amount = min(tokens_raw, held)
        if amount <= 0:
            raise SwapError("no tokens left to sell")
        sol0 = await self.sol_balance()
        offer = None
        direct_ok = (mint.endswith("pump") and getattr(self, "kp", None)
                     and time.monotonic() - _NO_DIRECT.get(mint, -1e9) >= NO_DIRECT_SECONDS)
        if _FAST.get() and direct_ok:
            # speed first: PumpPortal straight away; Jupiter only when PumpPortal can't sell it
            try:
                offer = await self._sell_direct_offer(mint, amount, held, bps, sol0)
                q = None
            except Exception as exc:
                log.info("sell %s: PumpPortal not available (%s)", mint[:8], str(exc)[:120])
                offer = None
                q = await self.quote(mint, SOL_MINT, amount, bps)
        elif self.s.live_best_route_sells and direct_ok:
            # best route: Jupiter's quote and a simulated PumpPortal sell at the same time; more SOL wins
            jq, offer = await asyncio.gather(self.quote(mint, SOL_MINT, amount, bps),
                                             self._sell_direct_offer(mint, amount, held, bps, sol0),
                                             return_exceptions=True)
            if isinstance(offer, BaseException):
                log.info("sell %s: PumpPortal not available (%s)", mint[:8], str(offer)[:120])
                offer = None
            if isinstance(jq, BaseException):
                if offer is None:
                    raise jq
                q = None
            else:
                q = jq
        else:
            q = await self.quote(mint, SOL_MINT, amount, bps)
        use_pp = False
        if offer is not None:
            if q is None:
                use_pp = True
            else:
                jup_sol = int(q["outAmount"]) / LAMPORTS - self.s.live_jupiter_fee_estimate_sol
                edge = route_edge_sell(offer[2], jup_sol)
                use_pp = edge * 100 < -self.s.live_best_route_margin_pct
                log.info("sell %s: PumpPortal %.5f SOL vs Jupiter %.5f SOL after fees -> %s", mint[:8], offer[2],
                         jup_sol, "PumpPortal" if use_pp else "Jupiter")
        async def send_pp(o: Any) -> tuple[str, bool]:
            try:
                return await self._send_tx(o[0], signed_b64=o[1], expect=o[3])
            except SwapError as exc:
                # pump.fun / PumpSwap slippage codes (6002-6004): nothing was sold, retry with a fresh price
                if not isinstance(exc, Dropped) and any(c in str(exc) for c in ("6002", "6003", "6004")):
                    raise SlippageError(f"PumpPortal sell: {exc}") from exc
                raise

        if use_pp:
            sig, ok = await send_pp(offer)
        else:
            try:
                sig, ok = await self._send(q, self._expect("sell", mint, amount, "jupiter", in_amount=amount),
                                           sim=(held, sol0))
            except QuoteRefused as exc:
                # the Jupiter quote looked wrong: exit through PumpPortal instead, whose price comes from simulating
                # its own transaction on-chain (not from Jupiter), with its own H1 minimum
                if offer is None and direct_ok:
                    try:
                        offer = await self._sell_direct_offer(mint, amount, held, bps, sol0)
                    except Exception as exc2:  # noqa: BLE001
                        log.info("sell %s: PumpPortal not available either (%s)", mint[:8], str(exc2)[:120])
                if offer is None:
                    raise
                log.warning("sell %s: %s; selling through PumpPortal instead", mint[:8], exc)
                use_pp = True
                sig, ok = await send_pp(offer)
        await asyncio.sleep(1)
        sold, sol1 = held - await self.token_balance(mint), await self.sol_balance()
        if sold <= 0:
            raise SwapError(f"sell {sig} {'not confirmed' if not ok else 'sold nothing'}")
        quoted = offer[2] if use_pp else int(q["outAmount"]) / LAMPORTS
        return Fill(sig, max(sol1 - sol0, 0.0), sold, px, quoted_sol=quoted * min(sold / amount, 1.0),
                    route="pumpportal" if use_pp else "jupiter")


def _refused(exc: Exception) -> Fill:
    raise StopRefused(str(exc)) from None


# A stopping worker starts no new trade, and waits for one already running (app/shutdown.py).
from app import shutdown as _shutdown  # noqa: E402

JupiterExecutor.buy = _shutdown.guarded("buy", _refused)(JupiterExecutor.buy)        # type: ignore[method-assign]
JupiterExecutor.sell = _shutdown.guarded("sell", _refused)(JupiterExecutor.sell)      # type: ignore[method-assign]


def _tx_deltas(tx: dict[str, Any], owner: str) -> dict[str, Any]:
    """What one parsed transaction changed for `owner`: SOL (incl. wrapped SOL, net of the fee), stablecoin USD
    and raw token amounts per mint. `order_sol` / `order_usd` / `vault`: what a Jupiter order paid for tokens it
    delivered to `owner`, and from which wallet (see _order_payer); 0 / None otherwise.

    Jupiter limit (trigger) orders also move tokens without a swap by the owner (2026-12-04, #1067): placing a sell
    order is a plain transfer of the tokens into the order's vault, a cancel brings them back, and a fill is signed
    by Jupiter's keeper, takes the tokens from the vault and pays the owner. So:
      `moved_out`  {mint: (to, raw)}     the owner signed and the tokens went to one other wallet, nothing came back
      `moved_in`   {mint: (from, raw)}   the owner signed and tokens came back from one other wallet, nothing paid
      `order_sales` {mint: (vault, raw)} someone else signed, a Jupiter program ran, one other wallet lost `raw` of
                                          the mint and the owner received SOL / stablecoins: a fill of a sell order
    A deposit is not a sale: what the owner received is booked when the fill happens (see wallet_sales)."""
    meta = tx.get("meta") or {}
    keys = [k["pubkey"] if isinstance(k, dict) else k for k in tx["transaction"]["message"]["accountKeys"]]
    sol = 0.0
    if owner in keys:
        i = keys.index(owner)
        sol = (meta["postBalances"][i] - meta["preBalances"][i]) / LAMPORTS
    tokens: dict[str, int] = {}
    others: dict[tuple[str, str], int] = {}          # (owner, mint) -> raw change, for every other wallet
    for sign, field in ((-1, "preTokenBalances"), (1, "postTokenBalances")):
        for b in meta.get(field) or []:
            raw = sign * int(b["uiTokenAmount"]["amount"])
            if b.get("owner") == owner:
                tokens[b["mint"]] = tokens.get(b["mint"], 0) + raw
            elif b.get("owner"):
                others[(b["owner"], b["mint"])] = others.get((b["owner"], b["mint"]), 0) + raw
    sol += tokens.pop(SOL_MINT, 0) / LAMPORTS
    usd = sum(tokens.pop(m, 0) / 10 ** dec for m, dec in STABLES.items())
    tokens = {m: v for m, v in tokens.items() if v}
    at = datetime.fromtimestamp(tx["blockTime"], timezone.utc) if tx.get("blockTime") else _now()
    signer = keys[0] if keys else None
    jupiter = bool(JUPITER_PROGRAMS & set(keys))
    order_sol = order_usd = 0.0
    vault = None
    if any(v > 0 for v in tokens.values()) and abs(sol) < 1e-6 and abs(usd) < 1e-6:
        vault, order_sol, order_usd = _order_payer(meta, keys, owner)
    moved_out: dict[str, tuple[str, int]] = {}
    moved_in: dict[str, tuple[str, int]] = {}
    order_sales: dict[str, tuple[str, int]] = {}
    if signer == owner and usd == 0 and sol > -0.05:          # fees and rent only, nothing bought or sold
        for m, v in tokens.items():
            peers = [w for (w, mm), d in others.items() if mm == m and d == -v]
            if len(peers) == 1:
                (moved_out if v < 0 else moved_in)[m] = (peers[0], abs(v))
    elif signer != owner and jupiter and not tokens and (sol > 1e-9 or usd > 0):
        losers = {mm: [(w, -d) for (w, m2), d in others.items() if m2 == mm and d < 0]
                  for (_, mm) in others if mm != SOL_MINT and mm not in STABLES}
        for m, ls in losers.items():
            if len(ls) == 1:
                order_sales[m] = ls[0]
    return {"sol": sol, "usd": usd, "tokens": tokens, "at": at, "order_sol": order_sol, "order_usd": order_usd,
            "vault": vault, "signer": signer, "moved_out": moved_out, "moved_in": moved_in,
            "order_sales": order_sales}


# Jupiter programs that fill an order the owner placed earlier: a keeper signs, and the SOL / stablecoins come out of
# the order's own vault, not the owner's wallet (2026-12-01: a limit buy of 攀豹豹 delivered 3.8M tokens with 1.5 SOL
# paid from the order and none from the wallet, so the bot took it for a transfer in and never tracked it)
JUPITER_PROGRAMS = {
    "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4",    # aggregator v6 (what the keeper routes through)
    "j1o2qRpjcyUwEvwtcfhEQefh773ZgjxcVRry7LDqg5X",    # limit order / trigger v2
    "jupoNjAxXgZ4rjzxzPMP4oxduvQsQtZzyknqvzYNrNu",    # limit order v1
    "DCA265Vj8a9CEuX1eb1LWRnDT7uK6q1xMipnNyatn23M",   # DCA / recurring
}


def _order_payer(meta: dict[str, Any], keys: list[str], owner: str) -> tuple[str | None, float, float]:
    """(vault, SOL, USD) an order paid in a transaction someone else signed that sent `owner` tokens through Jupiter.

    The vault is the one other wallet whose wrapped SOL / stablecoins only went down. A multi-hop route has more
    wallets that pay something, but they also receive (2026-12-04, #1039: the vault paid 45 USDC, an intermediate
    account took the USDC and paid wrapped SOL into the pool, the fee account took 0.09 USDC); the old rule, "exactly
    one wallet paid", saw two payers and booked nothing. What the vault paid includes Jupiter's fee: that is the
    owner's cost. Nothing when the owner signed (its own swap shows in its own balances), when no Jupiter program
    ran, or when no single wallet only paid."""
    if not keys or keys[0] == owner or not JUPITER_PROGRAMS & set(keys):
        return None, 0.0, 0.0
    pre = {b.get("accountIndex"): b for b in meta.get("preTokenBalances") or []}
    post = {b.get("accountIndex"): b for b in meta.get("postTokenBalances") or []}
    flows: dict[str, list[float]] = {}                # wallet -> [sol paid, usd paid, value received]
    for idx in set(pre) | set(post):
        b = post.get(idx) or pre.get(idx) or {}
        mint, who = b.get("mint"), b.get("owner")
        if who == owner or not who or (mint != SOL_MINT and mint not in STABLES):
            continue
        before = int(((pre.get(idx) or {}).get("uiTokenAmount") or {}).get("amount") or 0)
        after = int(((post.get(idx) or {}).get("uiTokenAmount") or {}).get("amount") or 0)
        f = flows.setdefault(who, [0.0, 0.0, 0.0])
        if before > after:
            if mint == SOL_MINT:
                f[0] += (before - after) / LAMPORTS
            else:
                f[1] += (before - after) / 10 ** STABLES[mint]
        elif after > before:
            f[2] += after - before
    payers = [(w, f) for w, f in flows.items() if (f[0] > 0 or f[1] > 0) and f[2] == 0]
    if len(payers) != 1:
        return None, 0.0, 0.0
    w, f = payers[0]
    return w, f[0], f[1]


def _order_paid(meta: dict[str, Any], keys: list[str], owner: str) -> tuple[float, float]:
    _, sol, usd = _order_payer(meta, keys, owner)
    return sol, usd


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _get(session: AsyncSession, key: str) -> str | None:
    row = await session.get(TrackerCursor, key)
    return row.value if row else None


async def _put(session: AsyncSession, key: str, value: str) -> None:
    row = await session.get(TrackerCursor, key)
    if row is None:
        session.add(TrackerCursor(key=key, value=value))
    else:
        row.value = value


LEASE_TTL_S = 120.0


async def hold_lease(session: AsyncSession, name: str, holder: str, ttl: float = LEASE_TTL_S) -> bool:
    """Take or renew the lease `name` for `holder` (compare-and-swap on one tracker_cursors row). Only the holder
    trades: a second worker started by mistake (two containers, a manual run next to the service) waits instead
    of signing the same wallets' swaps in parallel."""
    from sqlalchemy import update
    from sqlalchemy.exc import IntegrityError

    key = "lease:" + name
    now = time.time()
    value = f"{holder} {now + ttl:.0f}"
    row = await session.get(TrackerCursor, key)
    if row is None:
        session.add(TrackerCursor(key=key, value=value))
        try:
            await session.commit()
            return True
        except IntegrityError:
            await session.rollback()
            return False
    old = row.value or ""
    who, _, until = old.partition(" ")
    try:
        expired = float(until) < now
    except ValueError:
        expired = True
    if who != holder and not expired:
        return False
    res = await session.execute(update(TrackerCursor).where(TrackerCursor.key == key, TrackerCursor.value == old)
                                .values(value=value).execution_options(synchronize_session=False))
    await session.commit()
    if res.rowcount == 1:
        row.value = value
        return True
    return False


async def release_lease(session: AsyncSession, name: str, holder: str) -> None:
    """Give the lease back (only if `holder` still has it)."""
    from sqlalchemy import update

    await session.execute(update(TrackerCursor).where(TrackerCursor.key == "lease:" + name,
                                                      TrackerCursor.value.like(holder + " %"))
                          .values(value="").execution_options(synchronize_session=False))
    await session.commit()


def lease_holder_id() -> str:
    import os
    import socket
    import uuid

    return f"{socket.gethostname()[:20]}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


async def is_paused(session: AsyncSession) -> bool:
    return (await _get(session, PAUSED)) == "1"


async def set_paused(session: AsyncSession, paused: bool, *, actor: str = "system", source: str = "internal",
                     ip: str = "") -> bool:
    """Set the global buy pause and write who did it to the audit log (same transaction: the caller commits both).
    Returns the previous state. Every call is recorded, a no-op too, so the log shows each press."""
    before = await is_paused(session)
    await _put(session, PAUSED, "1" if paused else "0")
    from app.users import audit

    await audit(session, actor, "pause_global", "live", {"before": before, "after": bool(paused), "source": source}, ip)
    return before


async def audit_account_pause(session: AsyncSession, account: str, before: bool | None, after: bool | None, *,
                              actor: str, source: str, ip: str = "") -> None:
    """One audit row when an account's own buy pause changes (no row when it stays the same)."""
    if after is None or bool(before) == bool(after):
        return
    from app.users import audit

    await audit(session, actor, "pause_account", account,
                {"before": bool(before), "after": bool(after), "source": source}, ip)


async def request_manual_sell(session: AsyncSession, position_id: int, share: float) -> tuple[bool, str]:
    """Queue a manual sell; the worker (which holds the key) executes it within a few seconds."""
    if share not in (0.25, 0.5, 1.0):
        return False, "Share must be 25%, 50% or 100%"
    pos = await session.get(LivePosition, position_id)
    if pos is None or pos.status != "open":
        return False, "Position is not open"
    if pos.manual_sell_frac:
        return False, f"Already selling {pos.manual_sell_frac * 100:.0f}% of ${pos.symbol or pos.token_address[:6]}"
    pos.manual_sell_frac = share
    await session.commit()
    return True, f"Selling {share * 100:.0f}% of ${pos.symbol or pos.token_address[:6]}…"


async def set_position_target(session: AsyncSession, position_id: int, target_pct: float | None,
                              share: float | None, stop_pct: float | None, *, target_price: float | None = None,
                              stop_price: float | None = None, hands_off: bool | None = None) -> tuple[bool, str]:
    """The owner's sell target for one open position (None clears it), in % over the entry or by the coin's price
    (USD per token). hands_off: no bot rule sells it, only this target / stop. The worker checks every few seconds."""
    pos = await session.get(LivePosition, position_id)
    if pos is None or pos.status != "open":
        return False, "Position is not open"
    if target_price is not None or stop_price is not None:
        if (target_price is not None and not target_price > 0) or (stop_price is not None and not stop_price > 0):
            return False, "Prices must be above 0"
        if target_price is not None and stop_price is not None and stop_price >= target_price:
            return False, "The stop price must be below the target price"
        share = 1.0 if share is None else share
        if not 0.05 <= share <= 1.0:
            return False, "Share must be between 5% and 100%"
        pos.target_pct = pos.stop_pct = None
        pos.target_price, pos.stop_price = target_price, stop_price
        pos.target_share = share if target_price is not None else None
        pos.hands_off = bool(hands_off)
        await session.commit()
        sym = pos.symbol or pos.token_address[:6]
        parts = []
        if target_price is not None:
            parts.append(f"sell {share * 100:.0f}% at ${target_price:.6g}")
        if stop_price is not None:
            parts.append(f"sell all at ${stop_price:.6g}")
        return True, f"${sym}: " + ", ".join(parts) + (" · only your target/stop sell it" if hands_off else "")
    pos.target_price = pos.stop_price = None
    pos.hands_off = bool(hands_off) if hands_off is not None else None
    if target_pct is not None and not 1 <= target_pct <= 100_000:
        return False, "Target must be between +1% and +100000%"
    if stop_pct is not None:
        stop_pct = -abs(stop_pct)
        if not -99 <= stop_pct <= -1:
            return False, "Stop loss must be between -1% and -99%"
    share = 1.0 if share is None else share
    if not 0.05 <= share <= 1.0:
        return False, "Share must be between 5% and 100%"
    pos.target_pct, pos.target_share, pos.stop_pct = target_pct, (share if target_pct is not None else None), stop_pct
    await session.commit()
    sym = pos.symbol or pos.token_address[:6]
    if target_pct is None and stop_pct is None:
        if pos.hands_off:
            return True, f"Target cleared for ${sym} · only you sell it"
        return True, f"Target cleared for ${sym}"
    parts = []
    if target_pct is not None:
        parts.append(f"sell {share * 100:.0f}% at +{target_pct:g}%")
    if stop_pct is not None:
        parts.append(f"sell all at {stop_pct:g}%")
    return True, f"${sym}: " + ", ".join(parts) + (" · only your target/stop sell it" if pos.hands_off else "")


async def hold_with_target(session: AsyncSession, account: str, mode: str, mint: str, raw: int, symbol: str | None,
                           value_usd: float | None, share: float | None, target_price: float | None,
                           stop_price: float | None) -> tuple[bool, str]:
    """A sell price / stop price on any coin in an account's wallet (/live, Wallet tab). A coin the bot already holds
    gets the target on its position; any other coin becomes an owner-managed position (no leader, hands off) worth
    its value now, so the worker's target check sells it at the owner's prices."""
    if target_price is None and stop_price is None:
        return False, "Set a sell price or a stop price"
    if mint == SOL_MINT:
        return False, "SOL itself is not sold"
    pos = (await session.execute(select(LivePosition).where(
        LivePosition.token_address == mint, LivePosition.status == "open", LivePosition.mode == mode,
        _acct(account)).order_by(LivePosition.opened_at.desc()))).scalars().first()
    if pos is None:
        if raw <= 0:
            return False, "This wallet no longer holds that coin"
        if not value_usd or value_usd <= 0:
            return False, "No price for this coin yet, so it can't be watched"
        pos = LivePosition(
            mode=mode, account=account, token_address=mint, symbol=(symbol or mint[:6])[:60], leader_wallet=MANUAL,
            leader_trade_id=0, status="open", cost_usd=float(value_usd), sol_spent=0.0, tokens_raw=str(raw),
            tokens_bought_raw=str(raw), hands_off=True,
            fills=[{"side": "held", "tokens_raw": str(raw), "usd": round(float(value_usd), 2), "at": _now().isoformat()}])
        session.add(pos)
        await session.flush()
    return await set_position_target(session, pos.id, None, share, None, target_price=target_price,
                                     stop_price=stop_price, hands_off=True)


async def realized_24h(session: AsyncSession, mode: str, account: str = "main") -> float:
    since = _now() - timedelta(hours=24)
    v = (await session.execute(select(func.sum(LivePosition.pnl_usd)).where(
        LivePosition.mode == mode, LivePosition.status == "closed", LivePosition.closed_at >= since,
        _acct(account)))).scalar()
    return float(v or 0.0)


def _share(t: WalletTrade) -> float:
    """Share of its holding the leader just sold (1.0 = everything)."""
    if (t.kind or "") == "transfer":
        return 1.0                     # moved the tokens out: treat as an exit
    if t.remaining_amount is not None and t.remaining_amount <= 0:
        return 1.0
    if t.pct_sold:
        return min(max(t.pct_sold / 100.0, 0.0), 1.0)
    return 1.0


class CopyEngine:
    def __init__(self, executor: Executor, settings: Settings | None = None, notify=None,
                 account: Account | None = None, screener=None, send_to=None) -> None:
        self.x = executor
        self.send_to = send_to            # async (chat_id, text): the account owner's own chat
        self.screener = screener          # app.screen.TokenScreener, shared by all accounts; None = no check
        self.s = settings or get_settings()
        self.a = account or accounts_from_settings(self.s)[0]
        self.wallets = set(self.a.wallets)
        self.notify = notify or (lambda text: asyncio.sleep(0))
        self.cursor = _key(CURSOR, self.a.name)
        self._reconciled = 0.0              # monotonic time of the last wallet reconcile
        self._short_seen: dict[str, int] = {}   # mint -> reconciles in a row where the wallet held less
        self._extra_seen: dict[str, int] = {}   # mint -> reconciles in a row where the wallet held more
        self._extra_done: dict[str, int] = {}   # mint -> surplus already looked up (don't re-read history for it)
        self._extra_tries: dict[str, int] = {}  # mint -> lookups of a surplus that found no buy (retried a few times)
        self._priced = 0.0                  # monotonic time of the last take-capital price check
        self._fast_at = -1e9                # monotonic time of the last Jupiter price call for take-capital
        self._adopted = 0.0                 # monotonic time of the last look for the owner's own hand-bought tokens
        self._adopt_done: dict[str, int] = {}   # mint -> balance already looked up (no buy found / dust)
        self._held_snap: tuple[float, set[str]] | None = None   # (monotonic time, mints the wallet holds)
        self._said: dict[str, float] = {}    # repeating skip notices -> last time sent
        self._beat = float("-inf")          # monotonic time of the last heartbeat; the first step always writes one
        self._up_seen: dict[int, int] = {}  # position id -> checks in a row at or above the target
        self._quick_at = 0.0                # monotonic time of the last quick-exit check
        self._quick_seen: dict[int, int] = {}   # position id -> quick-exit readings in a row past TP / SL
        self.wake: asyncio.Event | None = None  # set by the WebSocket watcher when a copied wallet trades
        self._target_at = 0.0                   # last check of owner-set targets
        self._copy_sl_at = 0.0                  # last check of the copy stop loss
        self._copy_sl_seen: dict[int, int] = {}  # position id -> readings in a row under the stop
        self._wx_at = 0.0                          # last check of the wallets' own exits
        self._wx_seen: dict[int, int] = {}         # position id -> readings in a row past a wallet exit
        self._target_seen: dict[int, int] = {}  # position id -> readings in a row past its target / stop
        self._orders_at = 0.0                   # last check of the owner's price orders (app/orders.py)
        from app import curve_live

        self._curve_last = curve_live.last_id()  # curve signals (app/curve_live.py): only ones after we started
        self._order_seen: dict[int, int] = {}   # order id -> readings in a row past its trigger
        self._orders_blocked: str | None = None  # why open price orders wait (pause), logged once per change

    def update(self, account: Account) -> None:
        """New settings from the /accounts page; takes effect on the next step. A wallet whose options changed gets
        one Telegram note with its rules as the bot now runs them (user's request 2026-11-26)."""
        old = self.a.leaders
        self.a = account
        self.wallets = set(account.wallets)
        changed = [ld for w, ld in account.leaders.items() if w in old and old[w] != ld]
        if changed:
            text = "\n".join(f"{self._tag()} ⚙ {self._who(ld.wallet)}: {rules_text(ld, self)}" for ld in changed)
            try:
                asyncio.get_running_loop().create_task(self.notify(text))
            except RuntimeError:
                pass

    def _free(self, wallet: str) -> bool:
        ld = self.a.leaders.get(wallet)
        return ld.unconditional if ld else wallet in self.s.live_unconditional_wallets

    def _new_only(self, wallet: str) -> bool:
        ld = self.a.leaders.get(wallet)
        return ld.new_tokens_only if ld else wallet in self.s.live_new_tokens_only_wallets

    def _chase(self, wallet: str, free: bool) -> float | None:
        """Most we pay above the leader's own price, in %: its own limit, else the account default
        (a looser one for "no checks" leaders, which buy fresh launches that move fast)."""
        ld = self.a.leaders.get(wallet)
        if ld is not None and ld.max_chase_pct is not None:
            return ld.max_chase_pct
        return self.s.live_max_chase_pct_no_checks if free else self.s.live_max_chase_pct

    def _size(self, wallet: str) -> float:
        ld = self.a.leaders.get(wallet)
        return ld.size_usd if ld and ld.size_usd else self.a.size_usd

    @staticmethod
    def _capital_back(pos: LivePosition) -> bool:
        """The position already returned its cost (take-capital, trims or hand sales)."""
        return (pos.proceeds_usd or 0) >= (pos.cost_usd or 0) * 0.98 > 0

    def _hold(self, mint: str) -> bool:
        """Hold-only token: the bot never sells it by itself."""
        return mint in self.s.live_hold_mints

    def _quick_rule(self, pos: LivePosition) -> tuple[float, float, timedelta]:
        """(take-profit ratio, stop-loss ratio, time limit) for this position's wallet: its own, else the defaults."""
        ld = self.a.leaders.get(pos.leader_wallet or "")
        tp = ld.quick_tp_pct if ld and ld.quick_tp_pct is not None else self.s.live_quick_tp_pct
        sl = ld.quick_sl_pct if ld and ld.quick_sl_pct is not None else self.s.live_quick_sl_pct
        hours = ld.quick_hours if ld and ld.quick_hours is not None else self.s.live_quick_max_hold_minutes / 60
        return 1 + tp / 100, 1 + sl / 100, timedelta(hours=hours)

    def _quick(self, pos: LivePosition) -> bool:
        """This position's wallet has the quick-exit switch on (and the token is not hold-only)."""
        ld = self.a.leaders.get(pos.leader_wallet or "")
        return bool(ld and ld.quick_exit) and not self._hold(pos.token_address) and not pos.hands_off

    def _who(self, wallet: str | None, label: str | None = None) -> str:
        """The copied wallet as the alerts name it (user's request 2026-11-26): its label on this account's page,
        else the tracker's label, with the start of its address."""
        if not wallet or wallet == MANUAL or wallet.startswith("curve:"):
            return ""
        ld = self.a.leaders.get(wallet)
        name = (ld.label if ld and ld.label else "") or label or ""
        return f"{name} ({wallet[:6]})" if name and name != wallet[:6] else wallet[:6]

    def _ld(self, pos: LivePosition) -> Leader | None:
        return self.a.leaders.get(pos.leader_wallet or "")

    def _stop_for(self, pos: LivePosition) -> float | None:
        """This position's copy stop (% under entry, negative), or None: the wallet's own, else the default."""
        ld = self._ld(pos)
        if ld is None:
            return self.s.live_copy_sl_pct
        on = ld.stop if ld.stop is not None else not ld.mirror
        if not on:
            return None
        return ld.stop_pct if ld.stop_pct is not None else self.s.live_copy_sl_pct

    def _capital_goal(self, pos: LivePosition) -> float | None:
        """Take-capital target for this position, % up: the wallet's multiple, else the account's."""
        ld = self._ld(pos)
        if ld is not None and ld.take_capital_x:
            return (ld.take_capital_x - 1) * 100
        return self._take_capital_target()

    def _one_buy_day(self, wallet: str) -> bool:
        ld = self.a.leaders.get(wallet)
        if ld is None:
            return False
        return ld.one_buy_day if ld.one_buy_day is not None else ld.mirror

    def _takes_capital(self, pos: LivePosition) -> bool:
        """The position's wallet has "2x capital" on (the default; positions without a wallet: on)."""
        ld = self.a.leaders.get(pos.leader_wallet or "")
        return ld is None or ld.take_capital

    def _mirror(self, pos: LivePosition) -> bool:
        """This position's wallet is mirrored: only its sells (same share) take it out."""
        ld = self.a.leaders.get(pos.leader_wallet or "")
        return bool(ld and ld.mirror) and not self._hold(pos.token_address) and not pos.hands_off

    def _take_capital_target(self) -> float | None:
        t = self.a.take_capital_at_pct
        return self.s.live_take_capital_at_pct if t is _FROM_SETTINGS else t

    async def tell_user(self, text: str) -> None:
        """Note for a registered user's own chat. Never name or hint at the leader wallet."""
        if self.send_to is not None and self.a.user_chat_id:
            try:
                await self.send_to(self.a.user_chat_id, text)
            except Exception:
                log.warning("live: user note failed", exc_info=True)

    def _tag(self) -> str:
        tag = "🟢 LIVE" if self.x.mode == "live" else "🧪 DRY-RUN"
        return tag if self.a.name == "main" else f"{tag} [{self.a.name}]"

    def _mine(self):
        return (LivePosition.mode == self.x.mode, _acct(self.a.name))

    async def step(self, session: AsyncSession) -> None:
        max_id = (await session.execute(select(func.max(WalletTrade.id)))).scalar() or 0
        cur = await _get(session, self.cursor)
        if cur is None:                       # first run: copy from now on only
            await _put(session, self.cursor, str(max_id))
            await session.commit()
            return
        since = int(cur)
        if max_id > since:
            trades = (await session.execute(
                select(WalletTrade).where(WalletTrade.id > since, WalletTrade.chain == Chain.solana)
                .order_by(WalletTrade.id))).scalars().all()
            for t in trades:
                # the cursor moves past this trade BEFORE its swap is sent (at most once): a crash or restart
                # in the middle of a swap must never send it a second time. A swap that landed without its
                # position being written is picked up by the wallet reconciliation (_reconcile / hand buys).
                await _put(session, self.cursor, str(t.id))
                await session.commit()
                if t.wallet in self.wallets:
                    if (t.side or "buy") == "buy" and (t.kind or "buy") == "buy":
                        await self._on_buy(session, t)
                    elif (t.side or "") == "sell":
                        await self._on_sell(session, t)
                await session.commit()
            await _put(session, self.cursor, str(max_id))
            await session.commit()
        await self._housekeeping(session)
        if time.monotonic() - self._beat > 60:          # the host watchdog alerts when this goes stale
            self._beat = time.monotonic()
            await _put(session, _key(HEARTBEAT, self.a.name), _now().isoformat())
            await session.commit()

    # ---- buys --------------------------------------------------------------
    async def _skip_reason(self, session: AsyncSession, t: WalletTrade) -> str | None:
        if await is_paused(session):
            return "paused (/live on to resume)"
        if self.a.paused:
            return f"account {self.a.name} paused"
        from app.risk import check_account_limits

        if bad := check_account_limits(self._size(t.wallet), self.a.max_open_usd, self.a.max_daily_loss_usd):
            return f"account {self.a.name} limits invalid ({bad})"     # fail closed: never buy without limits
        ld = self.a.leaders.get(t.wallet)
        if ld is not None and not ld.enabled:
            return "leader off on this account"
        if t.token_address in self.s.blocked_mints():
            return "token blocked (never buy)"
        if self._new_only(t.wallet):
            if t.remaining_amount is not None:
                before = t.remaining_amount - t.amount          # leader's balance before this buy
                if before > max(t.amount, 1.0) * 1e-6:
                    return "already holding: leader added to a token it held (new tokens only)"
            elif not t.first_buy:                               # older rows without balances: fall back
                return "already holding: leader bought this token before (new tokens only)"
        sold = (await session.execute(select(WalletTrade.id).where(
            WalletTrade.wallet == t.wallet, WalletTrade.token_address == t.token_address,
            WalletTrade.side == "sell", WalletTrade.id > t.id).limit(1))).first()
        if sold and not (ld is not None and ld.ignore_sells):
            # it already sold again (DULX3e often flips in 3-4 s): buying now only pays the fees both ways
            return "leader already sold it"
        seen = utc(t.block_time) or utc(t.detected_at)
        if seen and (_now() - seen).total_seconds() > MAX_TRADE_AGE_SECONDS:
            return f"leader buy is {(_now() - seen).total_seconds() / 60:.0f} min old"
        free = self._free(t.wallet)            # copy as-is: no liquidity / chase / scanner check
        size = self._size(t.wallet)
        if not free and (t.liquidity_usd or 0) < self.s.live_min_liquidity_usd:
            return f"liquidity ${t.liquidity_usd or 0:,.0f} < ${self.s.live_min_liquidity_usd:,.0f}"
        exists = (await session.execute(select(LivePosition.id).where(
            LivePosition.token_address == t.token_address, LivePosition.status == "open",
            *self._mine()))).first()
        if exists:
            return "already holding"
        if self._one_buy_day(t.wallet) and (await session.execute(select(LivePosition.id).where(
                LivePosition.token_address == t.token_address, LivePosition.leader_wallet == t.wallet,
                LivePosition.status != "failed",
                LivePosition.opened_at >= _now() - timedelta(hours=MIRROR_ONE_BUY_HOURS), *self._mine())
                .limit(1))).first():
            return "already traded this coin from this wallet (one buy per coin a day)"
        open_cost = (await session.execute(select(func.sum(LivePosition.cost_usd)).where(
            LivePosition.status == "open", *self._mine()))).scalar() or 0.0
        if not open_cost + size <= self.a.max_open_usd + 1e-6:
            return f"limit: ${open_cost:,.0f} already open (max ${self.a.max_open_usd:,.0f})"
        loss = await realized_24h(session, self.x.mode, self.a.name)
        if not loss > -self.a.max_daily_loss_usd:
            return f"daily loss limit hit (${loss:,.2f} in 24h)"
        if self.x.mode == "live":
            bal = await self.x.sol_balance()
            try:
                px = await self.x.sol_price()
            except Exception:
                px = None
            if px and bal - self.s.live_sol_reserve < size / px:
                return f"not enough SOL ({bal:.3f})"
        return None

    async def _on_buy(self, session: AsyncSession, t: WalletTrade) -> None:
        sym = t.symbol or t.token_address[:6]
        t_pick = time.monotonic()
        seen = utc(t.detected_at)
        pickup = (_now() - seen).total_seconds() if seen else None      # tracker saw it -> engine took it
        why = await self._skip_reason(session, t)
        checks = time.monotonic() - t_pick
        if why:
            log.info("live: skip buy %s (%s)", sym, why)
            quiet = "already holding" in why or why.startswith(("leader off", "token blocked", "already traded"))
            if why.startswith("not enough SOL") or why.startswith("account ") or why.startswith("limit:"):
                # an unfunded, paused or full account would repeat this on every leader buy: say it every 6 h
                key = why.split(" ")[0]
                quiet = time.monotonic() - self._said.get(key, -1e9) < 6 * 3600
                if not quiet:
                    self._said[key] = time.monotonic()
            if not quiet:
                await self.notify(f"{self._tag()} ⏭ Skipped ${sym}: {why}{_ca(t.token_address)}")
                if why.startswith("not enough SOL"):
                    await self.tell_user(user_note(self.a.user_lang, "low_sol"))
                elif why.startswith("daily loss limit"):
                    await self.tell_user(user_note(self.a.user_lang, "loss_limit"))
            return
        free = self._free(t.wallet)
        if self.screener is not None and not free:
            res = await self.screener.check(t.token_address, self._who(t.wallet, t.wallet_label))
            if not res.ok:
                log.info("live: skip buy %s (scanner: %s)", sym, res.reason)
                await self.notify(f"{self._tag()} 🛡 Skipped ${sym}: scanner says {res.reason}{_ca(t.token_address)}")
                return
            log.info("live: %s passed the scanner (%s)", sym, res.reason)
        chase = self._chase(t.wallet, free)
        max_price = t.price_usd * (1 + chase / 100) if (t.price_usd and chase is not None) else None
        t_exec = time.monotonic()
        try:
            f = await self.x.buy(t.token_address, self._size(t.wallet), max_price=max_price,
                                 slippage_bps=self.s.live_slippage_bps_unconditional if free else None)
        except ChaseError as exc:
            over = (exc.pay / t.price_usd - 1) * 100
            log.info("live: skip buy %s (price +%.0f%% over the leader's, limit +%.0f%%)", sym, over, chase)
            await self.notify(f"{self._tag()} ⏭ Skipped ${sym}: price already +{over:.0f}% above where "
                              f"{self._who(t.wallet, t.wallet_label)} bought (limit +{chase:.0f}%){_ca(t.token_address)}")
            return
        except StopRefused as exc:
            # the cursor already moved past this trade (at most once): a buy refused while stopping is not copied
            log.info("live: skip buy %s (%s)", sym, exc)
            return
        except Exception as exc:
            log.warning("live: buy %s failed: %s", sym, exc)
            session.add(LivePosition(mode=self.x.mode, account=self.a.name, token_address=t.token_address, symbol=t.symbol or "",
                                     leader_wallet=t.wallet, leader_trade_id=t.id, status="failed",
                                     cost_usd=0.0, error=str(exc)[:300], closed_at=_now()))
            await self.notify(f"{self._tag()} ❌ Buy ${sym} failed: {str(exc)[:200]}{_ca(t.token_address)}")
            return
        timing = {"block_to_seen": round((seen - utc(t.block_time)).total_seconds(), 2) if seen and t.block_time else None,
                  "pickup": round(pickup, 2) if pickup is not None else None, "checks": round(checks, 2),
                  **(getattr(f, "timing", None) or {}), "buy_call": round(time.monotonic() - t_exec, 2)}
        if t.block_time:
            timing["block_to_bought"] = round((_now() - utc(t.block_time)).total_seconds(), 2)
        session.add(LivePosition(
            mode=self.x.mode, account=self.a.name, token_address=t.token_address, symbol=t.symbol or "", leader_wallet=t.wallet,
            leader_trade_id=t.id, status="open", cost_usd=f.usd, sol_spent=f.sol, tokens_raw=str(f.tokens_raw),
            tokens_bought_raw=str(f.tokens_raw), buy_signature=f.signature,
            fills=[{"side": "buy", "sig": f.signature, "sol": f.sol, "tokens_raw": str(f.tokens_raw),
                    "usd": round(f.usd, 2), "at": _now().isoformat(), "timing": timing}],
        ))
        log.info("live: timing BUY %s [%s] %s", sym, self.a.name,
                 " ".join(f"{k}={v}" for k, v in timing.items() if v is not None))
        log.info("live: BUY %s for %.4f SOL ($%.2f) %s", sym, f.sol, f.usd, f.signature)
        await self.notify(f"{self._tag()} ✅ Bought ${sym} for {f.sol:.4f} SOL (${f.usd:,.2f})\n"
                          f"Copying {self._who(t.wallet, t.wallet_label)}{_ca(t.token_address)}\n{self._tx(f.signature)}")
        await self.tell_user(user_note(self.a.user_lang, "bought", sym=sym, usd=f.usd, tx=self._tx(f.signature)))

    # ---- sells -------------------------------------------------------------
    async def _on_sell(self, session: AsyncSession, t: WalletTrade) -> None:
        pos = (await session.execute(select(LivePosition).where(
            LivePosition.token_address == t.token_address, LivePosition.leader_wallet == t.wallet,
            LivePosition.status == "open", *self._mine()))).scalars().first()
        share = _share(t)
        if share >= 0.99:
            await self._exit_alert(t, pos)
        if self._hold(t.token_address):
            sym = t.symbol or t.token_address[:6]
            if pos is not None:
                pos.leader_trade_id = t.id
                await session.commit()
                log.info("live: %s is hold-only: leader sold %.0f%%, keeping it", sym, share * 100)
                await self.notify(f"{self._tag()} 🔒 {self._who(t.wallet, t.wallet_label)} sold {share * 100:.0f}% of "
                                  f"${sym}, but ${sym} is hold-only: keeping it (sell by hand if you want){_ca(t.token_address)}")
            return
        if pos is not None and pos.hands_off:
            # the owner manages it: only their target / stop (or a sell from the page) takes it out
            pos.leader_trade_id = t.id
            await session.commit()
            log.info("live: %s is managed by the owner: ignoring leader sell %.0f%%",
                     pos.symbol or pos.token_address[:6], share * 100)
            return
        ld = self.a.leaders.get(t.wallet)
        if pos is not None and ld is not None and ld.ignore_sells:
            # the user's rule for fast wallets: its sells are not followed; quick exit / max hold take it out
            pos.leader_trade_id = t.id
            await session.commit()
            log.info("live: %s ignoring %s's sell (%.0f%%): its sells are not followed",
                     t.symbol or t.token_address[:6], self._who(t.wallet, t.wallet_label), share * 100)
            return
        if pos is not None and self._mirror(pos):
            # mirror: sell the same share it sold, every time
            pos.leader_trade_id = t.id
            await self._sell(session, pos, share, "leader_sold" if share >= 0.99 else "leader_trim")
            await session.commit()
        elif pos is not None and self._quick(pos):
            # quick exit: the wallet's first sell (any size) takes the whole position out
            pos.leader_trade_id = t.id
            await self._sell(session, pos, 1.0, "leader_sold")
            await session.commit()
        elif pos is not None:
            pos.leader_trade_id = t.id
            if share < 0.99 and self.s.live_follow_after_trim:
                sym = pos.symbol or pos.token_address[:6]
                if self._took_half(pos) and not self._following(pos):
                    # 50% already sold at 2x: the rest leaves only on the leader's full exit
                    await session.commit()
                    log.info("live: %s 50%% already out at 2x: ignoring leader trim %.0f%%", sym, share * 100)
                    await self.notify(f"{self._tag()} ⏸ {self._who(t.wallet, t.wallet_label)} sold {share * 100:.0f}% of "
                                      f"${sym}; half was already sold at 2x, the rest waits for its full exit{_ca(pos.token_address)}")
                else:
                    # the leader trims before 2x: copy it, and from now on follow every sell of this token
                    await self._sell(session, pos, share, "leader_trim")
                    await session.commit()
            elif share < 0.99 and self.s.live_bag_waits_for_full_exit and self._capital_back(pos):
                # the capital is already out: the profit bag ignores partial sells and leaves only when the
                # leader sells everything
                await session.commit()
                sym = pos.symbol or pos.token_address[:6]
                log.info("live: %s capital already out: ignoring leader trim %.0f%%", sym, share * 100)
                await self.notify(f"{self._tag()} ⏸ {self._who(t.wallet, t.wallet_label)} sold {share * 100:.0f}% of ${sym}; "
                                  f"your capital is already out, so the rest waits for its full exit{_ca(pos.token_address)}")
            elif share < 0.99 and not self.s.live_copy_trims:
                # the user's rule: partial sells are not copied; the rest leaves on the leader's full exit
                await session.commit()
                sym = pos.symbol or pos.token_address[:6]
                log.info("live: %s ignoring leader trim %.0f%%", sym, share * 100)
                await self.notify(f"{self._tag()} ⏸ {self._who(t.wallet, t.wallet_label)} sold {share * 100:.0f}% of ${sym}; "
                                  f"partial sells are not copied, the rest waits for its full exit{_ca(pos.token_address)}")
            elif share < 0.99 and self.s.live_trim_cap_pct is not None:
                await self._capped_trim(session, pos, t, share)
            else:
                await self._sell(session, pos, share, "leader_sold" if share >= 0.99 else "leader_trim")
                await session.commit()
        if self.s.live_sell_manual_with_leader and self.x.mode == "live":
            await self._sell_manual(session, t, share)

    async def _may_hold(self, mint: str) -> bool:
        """Could this wallet hold `mint`? From one list of the wallet's coins, at most LIVE_HELD_SNAPSHOT_SECONDS
        old, so a sell by a followed wallet of a coin we don't have costs no RPC call (2026-11-23: one balance
        read per account on every such sell kept Helius over its per-second limit). True when unsure."""
        if not hasattr(self.x, "wallet_tokens"):
            return True
        now = time.monotonic()
        if self._held_snap is None or now - self._held_snap[0] >= self.s.live_held_snapshot_seconds:
            try:
                held = await self.x.wallet_tokens()
            except Exception:
                return True
            self._held_snap = (now, {m for m, amount in held.items() if amount > 0})
        return mint in self._held_snap[1]

    async def _exit_alert(self, t: WalletTrade, pos: LivePosition | None) -> None:
        """The user's alert: a copied wallet sold ALL of a token this account still holds (bot or hand-bought)."""
        sym = t.symbol or t.token_address[:6]
        who = self._who(t.wallet, t.wallet_label)
        held_by_hand = 0
        if pos is None:
            if self.x.mode != "live" or not await self._may_hold(t.token_address):
                return
            try:
                held_by_hand = await self.x.token_balance(t.token_address)
            except Exception:
                return
            if held_by_hand <= 0:
                return
        ld = self.a.leaders.get(t.wallet)
        if pos is None:
            what = "you still hold it (not a bot position): sell by hand if you want"
        elif self._hold(t.token_address):
            what = "it is hold-only: the bot keeps it"
        elif pos.hands_off:
            what = "you manage it: only your target / stop sell it"
        elif ld is not None and ld.ignore_sells:
            what = "its sells are ignored: the bot keeps it (quick exit / max hold)"
        else:
            what = "the bot sells its position now"
        pnl = ""
        if pos is not None and pos.cost_usd:
            pnl = f" · in ${pos.cost_usd:,.2f}, out so far ${pos.proceeds_usd or 0:,.2f}"
        await self.notify(f"{self._tag()} 🚪 {who} sold ALL its ${sym}{pnl}\n{what}{_ca(t.token_address)}")

    @staticmethod
    def _following(pos: LivePosition) -> bool:
        """The leader trimmed this token and we copied it: the position follows its sells, no 50% at 2x."""
        return any(f.get("reason") == "leader_trim" for f in (pos.fills or []))

    @staticmethod
    def _took_half(pos: LivePosition) -> bool:
        return any(f.get("reason") == "take_capital" for f in (pos.fills or []))

    def _cap_room(self, pos: LivePosition) -> int:
        """Tokens that may still be sold before LIVE_TRIM_CAP_PCT of the position is sold in all."""
        held = int(pos.tokens_raw)
        bought = int(pos.tokens_bought_raw or 0) or held
        return max(held - int(bought * (1 - self.s.live_trim_cap_pct / 100)), 0)

    async def _capped_trim(self, session: AsyncSession, pos: LivePosition, t: WalletTrade, share: float) -> None:
        """Copy a leader's partial sell only until LIVE_TRIM_CAP_PCT of the position has been sold in all; the rest
        waits for the leader's full exit."""
        cap = self.s.live_trim_cap_pct / 100
        held = int(pos.tokens_raw)
        bought = int(pos.tokens_bought_raw or 0) or held
        room = held - int(bought * (1 - cap))          # tokens we may still sell before the cap
        want = int(held * share)
        sym = pos.symbol or pos.token_address[:6]
        who = self._who(t.wallet, t.wallet_label)
        if room <= bought // 100 or held <= 0:          # under 1% left before the cap: treat it as reached
            await session.commit()
            log.info("live: %s trim cap reached: ignoring leader trim %.0f%%", sym, share * 100)
            await self.notify(f"{self._tag()} ⏸ {who} sold {share * 100:.0f}% of ${sym}; {cap * 100:.0f}% is already "
                              f"sold, so the rest waits for its full exit{_ca(pos.token_address)}")
            return
        take = min(want, room)
        await self._sell(session, pos, (take + 0.5) / held, "leader_trim")   # +0.5: int() in _sell lands on take
        await session.commit()
        if take < want:
            await self.notify(f"{self._tag()} ⏸ ${sym}: sold only up to {cap * 100:.0f}% of the position; "
                              f"the rest waits for the leader's full exit{_ca(pos.token_address)}")

    async def _sell_manual(self, session: AsyncSession, t: WalletTrade, share: float) -> None:
        """Tokens the owner bought by hand in this wallet follow the leader out too (same share): the hand buys
        the bot adopted as "manual" positions, never one the owner put on hold (hands off).

        Tokens in the wallet with no position at all are the owner's own and are never sold here: coins moved in
        from another wallet, airdrops, hand buys older than the adoption window (2026-11-24: MOMO moved from main,
        where it was on hold, to brothers was sold in full when a brothers leader sold it)."""
        rows = (await session.execute(select(LivePosition).where(
            LivePosition.token_address == t.token_address, LivePosition.status == "open",
            LivePosition.leader_wallet == MANUAL, LivePosition.hands_off.isnot(True), *self._mine()))).scalars().all()
        for pos in rows:
            if self._hold(t.token_address):
                break
            log.info("live: manual %s follows %s out (%.0f%%)", pos.symbol or t.token_address[:6],
                     self._who(t.wallet, t.wallet_label), share * 100)
            await self._sell(session, pos, share, "leader_sold" if share >= 0.99 else "leader_trim")
            await session.commit()

    async def _sell(self, session: AsyncSession, pos: LivePosition, share: float, reason: str) -> bool:
        held = int(pos.tokens_raw)
        amount = held if share >= 0.99 else int(held * share)
        sym = pos.symbol or pos.token_address[:6]
        if amount <= 0:
            return False
        fast = _FAST.set(self.s.live_curve_fast and (pos.leader_wallet or "").startswith("curve:"))
        try:
            f = await self.x.sell(pos.token_address, amount)
        except StopRefused as exc:
            # not a failed sell: nothing was sent. The position keeps its targets and stops, and the next worker
            # sells it on its own checks; an owner's manual sell request is put back so it is not lost.
            if reason == "manual":
                pos.manual_sell_frac = share
            log.info("live: sell %s not started (%s)", sym, exc)
            return False
        except Exception as exc:
            attempts = sum(1 for x in (pos.fills or []) if x.get("side") == "sell_failed") + 1
            pos.fills = [*(pos.fills or []), {"side": "sell_failed", "share": share, "reason": reason,
                                              "error": str(exc)[:200], "at": _now().isoformat()}]
            pos.error = str(exc)[:300]
            log.warning("live: sell %s failed (%d): %s", sym, attempts, exc)
            if "no tokens left" in str(exc):
                self._reconciled = 0.0          # sold by hand? check the wallet on the next step
            if attempts in (1, MAX_SELL_ATTEMPTS):
                await self.notify(f"{self._tag()} ⚠️ Sell ${sym} failed{' again, giving up retries' if attempts >= MAX_SELL_ATTEMPTS else ', retrying'}: "
                                  f"{str(exc)[:160]}{_ca(pos.token_address)}")
            return False
        finally:
            _FAST.reset(fast)
        pos.error = None
        remaining = max(held - f.tokens_raw, 0)
        if share >= 0.99:
            remaining = 0
        pos.tokens_raw = str(remaining)
        pos.proceeds_sol += f.sol
        pos.proceeds_usd += f.usd
        pos.fills = [*(f2 for f2 in (pos.fills or []) if f2.get("side") != "sell_failed"),
                     {"side": "sell", "sig": f.signature, "sol": f.sol, "tokens_raw": str(f.tokens_raw),
                      "usd": round(f.usd, 2), "reason": reason, "at": _now().isoformat(),
                      **({"quoted_sol": round(f.quoted_sol, 6), "route": f.route}
                         if getattr(f, "quoted_sol", None) else {})}]
        done = remaining == 0
        if done:
            pos.status, pos.closed_at, pos.exit_reason = "closed", _now(), reason
            pos.pnl_usd = pos.proceeds_usd - pos.cost_usd
        log.info("live: SELL %s %.0f%% for %.4f SOL ($%.2f) %s", sym, share * 100, f.sol, f.usd, f.signature)
        tail = (f"\nClosed: P&L {'+' if pos.pnl_usd >= 0 else '−'}${abs(pos.pnl_usd):,.2f}" if done
                else f"\nStill holding {100 - share * 100:.0f}% of the position")
        who = self._who(pos.leader_wallet)
        if who:
            tail += f"\nCopied from {who}"
        tail += sell_gap_text(f)
        await self.notify(f"{self._tag()} 💰 Sold {share * 100:.0f}% of ${sym} for {f.sol:.4f} SOL (${f.usd:,.2f})"
                          f" · {reason.replace('_', ' ')}{tail}{_ca(pos.token_address)}\n{self._tx(f.signature)}")
        await self.tell_user(user_note(self.a.user_lang, "sold", sym=sym, usd=f.usd, share=share, done=done,
                                       reason=reason, pnl=pos.pnl_usd or 0, tx=self._tx(f.signature)))
        return True

    async def _reconcile(self, session: AsyncSession) -> None:
        """Book tokens the owner sold by hand (e.g. in Phantom) so open positions and P&L match the wallet.

        For every token, compare what the open positions say we hold with the wallet's real balance. When the
        wallet holds less on two checks in a row, read the wallet's own history for the sales that are not the
        bot's, and book what they really received (SOL + stablecoins) into the positions, oldest first. A position
        whose tokens are all gone closes as "sold_by_hand". Nothing is booked if the history can't be read fully.
        """
        if self.x.mode != "live" or not hasattr(self.x, "wallet_sales"):
            return
        if time.monotonic() - self._reconciled < self.s.live_reconcile_seconds:
            return
        self._reconciled = time.monotonic()
        opened = (await session.execute(select(LivePosition).where(
            LivePosition.status == "open", *self._mine()).order_by(LivePosition.opened_at, LivePosition.id)
        )).scalars().all()
        by_mint: dict[str, list[LivePosition]] = {}
        for p in opened:
            by_mint.setdefault(p.token_address, []).append(p)
        short: dict[str, int] = {}
        extra: dict[str, int] = {}
        for mint, ps in by_mint.items():
            try:
                held = await self.x.token_balance(mint)
            except Exception as exc:
                log.warning("live: reconcile balance %s failed: %s", mint[:8], exc)
                continue
            missing = sum(int(p.tokens_raw) for p in ps) - held
            if missing > 0:
                self._short_seen[mint] = self._short_seen.get(mint, 0) + 1
                if self._short_seen[mint] >= 2:          # one odd RPC answer never books anything
                    short[mint] = missing
            else:
                self._short_seen.pop(mint, None)
            if missing < 0 and self.s.live_book_hand_buys and self._extra_done.get(mint) != -missing:
                self._extra_seen[mint] = self._extra_seen.get(mint, 0) + 1
                if self._extra_seen[mint] >= 2:
                    extra[mint] = -missing
            else:
                self._extra_seen.pop(mint, None)
        for d in (self._short_seen, self._extra_seen, self._extra_done):
            for mint in list(d):
                if mint not in by_mint:
                    d.pop(mint)
        if extra and hasattr(self.x, "wallet_buys"):
            await self._book_hand_buys(session, by_mint, extra)
        if not short:
            return
        rows = (await session.execute(select(LivePosition).where(
            LivePosition.token_address.in_(list(short)), *self._mine()))).scalars().all()
        known = {p.buy_signature for p in rows if p.buy_signature}
        for p in rows:
            for f in p.fills or []:
                known.update(s for s in [f.get("sig"), *(f.get("sigs") or [])] if s)
        since = min(utc(p.opened_at) for m in short for p in by_mint[m]) - timedelta(minutes=2)
        vkey = f"jupvaults:{self.x.pubkey}"
        try:
            if hasattr(self.x, "order_vaults"):
                self.x.order_vaults |= set(json.loads(await _get(session, vkey) or "[]"))
            sales = await self.x.wallet_sales(set(short), since)
            px = await self.x.sol_price()
        except Exception as exc:
            log.warning("live: reconcile history failed: %s", exc)
            return
        vaults = sorted(getattr(self.x, "order_vaults", None) or ())
        if vaults and json.dumps(vaults) != (await _get(session, vkey) or "[]"):
            await _put(session, vkey, json.dumps(vaults))
        lines = []
        for mint, missing in short.items():
            hs = [h for h in sales.get(mint, []) if h["sig"] not in known]
            sold = sum(h["tokens_raw"] for h in hs)
            parked = (getattr(self.x, "in_orders", None) or {}).get(mint, 0)
            if sold <= 0:
                if parked >= missing:
                    log.info("live: %s: %d raw in an open Jupiter order, booked when it fills", mint[:8], parked)
                else:
                    log.warning("live: %s: wallet holds %d fewer tokens than open positions but no sale was found",
                                mint[:8], missing)
                continue
            missing = max(missing - parked, 0)     # tokens still in an open order are not sold yet
            if missing <= 0:
                continue
            booked = min(missing, sold)
            k = booked / sold                   # share of those sales that were the bot's tokens
            sol_in = sum(h["sol"] for h in hs) * k
            usd_in = sol_in * px + sum(h["usd"] for h in hs) * k
            when = max(h["at"] for h in hs)
            sigs = [h["sig"] for h in hs]
            left = booked
            for p in by_mint[mint]:
                if left <= 0:
                    break
                take = min(int(p.tokens_raw), left)
                if take <= 0:
                    continue
                left -= take
                part = take / booked
                p.tokens_raw = str(int(p.tokens_raw) - take)
                p.proceeds_sol += sol_in * part
                p.proceeds_usd += usd_in * part
                p.fills = [*(f for f in (p.fills or []) if f.get("side") != "sell_failed"),
                           {"side": "sell_hand", "sigs": sigs, "sol": sol_in * part, "tokens_raw": str(take),
                            "usd": round(usd_in * part, 2), "reason": "sold_by_hand", "at": when.isoformat()}]
                p.error = None
                sym = p.symbol or mint[:6]
                if int(p.tokens_raw) == 0:
                    p.status, p.closed_at, p.exit_reason = "closed", when, "sold_by_hand"
                    p.pnl_usd = p.proceeds_usd - p.cost_usd
                    lines.append(f"${sym}: closed, P&L {'+' if p.pnl_usd >= 0 else '−'}${abs(p.pnl_usd):,.2f}")
                else:
                    lines.append(f"${sym}: {take / int(p.tokens_bought_raw or take) * 100:.0f}% sold by hand")
            self._short_seen.pop(mint, None)
            log.info("live: booked %d raw %s sold by hand for %.4f SOL ($%.2f) %s", booked, mint[:8], sol_in,
                     usd_in, ",".join(s[:10] for s in sigs))
        await session.commit()
        if lines:
            await self.notify(f"{self._tag()} 🧾 Found sales you made by hand in the wallet, P&L updated:\n"
                              + "\n".join(lines))
            await self.tell_user(user_note(self.a.user_lang, "hand", lines="\n".join(lines)))

    async def _book_hand_buys(self, session: AsyncSession, by_mint: dict[str, list[LivePosition]],
                              extra: dict[str, int]) -> None:
        """Tokens the owner bought by hand (e.g. in Phantom) of a token the bot holds join that open position:
        its cost (total entry), tokens and P&L then include them, and they follow the leader's sells with it.
        Only real purchases count (SOL or stablecoins spent); a plain transfer in stays the owner's own."""
        rows = (await session.execute(select(LivePosition).where(
            LivePosition.token_address.in_(list(extra)), *self._mine()))).scalars().all()
        known = {p.buy_signature for p in rows if p.buy_signature}
        for p in rows:
            for f in p.fills or []:
                known.update(s for s in [f.get("sig"), *(f.get("sigs") or [])] if s)
        # a bot position: buys from just before it opened. A manual one (the owner's own coin) may have earlier hand
        # buys the adoption missed, as far back as adoption looks (2026-12-01: a Jupiter limit buy filled 8 minutes
        # before the direct buy that opened the position, and this window never reached it)
        since = min(utc(p.opened_at) - (timedelta(hours=self.s.live_adopt_lookback_hours) if p.leader_wallet == MANUAL
                                        else timedelta(minutes=2)) for m in extra for p in by_mint[m])
        try:
            buys = await self.x.wallet_buys(set(extra), since)
            px = await self.x.sol_price()
        except Exception as exc:
            log.warning("live: hand-buy history failed: %s", exc)
            return
        lines = []
        for mint, surplus in extra.items():
            self._extra_done[mint], self._extra_seen[mint] = surplus, 0
            hs = [h for h in buys.get(mint, []) if h["sig"] not in known and (h["sol"] > 1e-4 or h["usd"] > 0.01)]
            got = sum(h["tokens_raw"] for h in hs)
            if got <= 0:
                # no buy found (yet: the transaction may not be readable at first); look again a few times, then
                # leave the surplus as the owner's own (a transfer in)
                self._extra_tries[mint] = self._extra_tries.get(mint, 0) + 1
                if self._extra_tries[mint] < HAND_BUY_TRIES:
                    self._extra_done.pop(mint, None)
                continue
            self._extra_tries.pop(mint, None)
            booked = min(surplus, got)
            k = booked / got
            sol_out = sum(h["sol"] for h in hs) * k
            usd_out = sol_out * px + sum(h["usd"] for h in hs) * k
            p = by_mint[mint][-1]                       # the newest open position of this token
            p.tokens_raw = str(int(p.tokens_raw) + booked)
            p.tokens_bought_raw = str(int(p.tokens_bought_raw or 0) + booked)
            p.cost_usd += usd_out
            p.sol_spent += sol_out
            p.fills = [*(p.fills or []), {"side": "buy_hand", "sigs": [h["sig"] for h in hs], "sol": sol_out,
                                          "tokens_raw": str(booked), "usd": round(usd_out, 2),
                                          "at": max(h["at"] for h in hs).isoformat()}]
            self._extra_done[mint] = 0
            sym = p.symbol or mint[:6]
            lines.append(f"${sym}: +${usd_out:,.2f} added by hand, total entry now ${p.cost_usd:,.2f}")
            log.info("live: booked %d raw %s bought by hand for %.4f SOL ($%.2f) into position %d", booked,
                     mint[:8], sol_out, usd_out, p.id)
        await session.commit()
        if lines:
            await self.notify(f"{self._tag()} 🧾 Found buys you made by hand in the wallet, added to the position:\n"
                              + "\n".join(lines))

    async def _adopt_hand_buys(self, session: AsyncSession) -> None:
        """Tokens the owner bought by hand that the bot does not hold become a "manual" position (no leader): the
        bot takes the capital out at the take-capital target and books hand sales, and never sells it for max hold.
        Only real purchases count (SOL or stablecoins spent) within LIVE_ADOPT_LOOKBACK_HOURS; airdrops and
        transfers in stay the owner's own."""
        if not self.s.live_adopt_hand_buys or self.x.mode != "live" or not hasattr(self.x, "wallet_tokens"):
            return
        if time.monotonic() - self._adopted < self.s.live_reconcile_seconds:
            return
        self._adopted = time.monotonic()
        try:
            held = await self.x.wallet_tokens()
        except Exception as exc:
            log.warning("live: adopt balances failed: %s", exc)
            return
        opened = {p.token_address for p in (await session.execute(select(LivePosition).where(
            LivePosition.status == "open", *self._mine()))).scalars().all()}
        skip = set(STABLES) | {SOL_MINT} | set(self.s.live_hold_mints)
        new = {m: b for m, b in held.items()
               if m not in opened and m not in skip and self._adopt_done.get(m) != b}
        self._adopt_done = {m: b for m, b in self._adopt_done.items() if m in held}
        if not new:
            return
        rows = (await session.execute(select(LivePosition).where(
            LivePosition.token_address.in_(list(new)), *self._mine()))).scalars().all()
        known = {p.buy_signature for p in rows if p.buy_signature}
        for p in rows:
            for f in p.fills or []:
                known.update(s for s in [f.get("sig"), *(f.get("sigs") or [])] if s)
        since = _now() - timedelta(hours=self.s.live_adopt_lookback_hours)
        try:
            buys = await self.x.wallet_buys(set(new), since)
            px = await self.x.sol_price()
        except Exception as exc:
            log.warning("live: adopt history failed: %s", exc)
            return
        lines = []
        for mint, bal in new.items():
            self._adopt_done[mint] = bal
            hs = [h for h in buys.get(mint, []) if h["sig"] not in known and (h["sol"] > 1e-4 or h["usd"] > 0.01)]
            got = sum(h["tokens_raw"] for h in hs)
            if got <= 0:
                continue
            tokens = min(bal, got)
            k = tokens / got
            sol_out = sum(h["sol"] for h in hs) * k
            usd_out = sol_out * px + sum(h["usd"] for h in hs) * k
            sym = (await self.x.token_symbol(mint) if hasattr(self.x, "token_symbol") else None) or mint[:6]
            first = min(h["at"] for h in hs)
            session.add(LivePosition(
                mode=self.x.mode, account=self.a.name, token_address=mint, symbol=sym, leader_wallet=MANUAL,
                leader_trade_id=0, status="open", cost_usd=usd_out, sol_spent=sol_out, tokens_raw=str(tokens),
                tokens_bought_raw=str(tokens), buy_signature=hs[0]["sig"], opened_at=first,
                fills=[{"side": "buy_hand", "sigs": [h["sig"] for h in hs], "sol": sol_out, "tokens_raw": str(tokens),
                        "usd": round(usd_out, 2), "at": max(h["at"] for h in hs).isoformat()}]))
            lines.append(f"${sym}: ${usd_out:,.2f} entry")
            log.info("live: adopted %s bought by hand: %d raw for %.4f SOL ($%.2f)", mint[:8], tokens, sol_out, usd_out)
        await session.commit()
        if lines:
            target = self._take_capital_target()
            await self.notify(f"{self._tag()} 🧾 Tracking tokens you bought by hand"
                              + (f" (capital comes out at +{target:.0f}%)" if target else "") + ":\n" + "\n".join(lines))

    async def _take_capital(self, session: AsyncSession) -> None:
        """Position up LIVE_TAKE_CAPITAL_AT_PCT (value now + already sold vs cost): sell tokens worth what is still
        missing to get the cost back, once per position. The rest keeps following the leader's sells."""
        if not hasattr(self.x, "token_prices"):
            return
        if time.monotonic() - self._priced < self.s.live_take_capital_check_seconds:
            return
        self._priced = time.monotonic()
        opened = (await session.execute(select(LivePosition).where(
            LivePosition.status == "open", *self._mine()))).scalars().all()
        def taken(p: LivePosition) -> bool:
            # capital was taken at this entry level already; a hand add-on raises the cost and allows it again
            return any(f.get("reason") == "take_capital" and float(f.get("cost_at") or p.cost_usd) >= p.cost_usd - 0.01
                       for f in (p.fills or []))

        capped = self.s.live_trim_cap_pct is not None
        todo = [p for p in opened
                if not self._hold(p.token_address)
                and not p.hands_off                                            # the owner manages it
                and not self._quick(p)                                         # quick exit has its own targets
                and not taken(p)
                and self._takes_capital(p)                                     # the wallet's switch on the page
                and self._capital_goal(p) is not None                          # a target: the wallet's or the account's
                # following the leader instead (a mirrored position follows it anyway and still takes its capital)
                and not (self.s.live_follow_after_trim and self._following(p) and not self._mirror(p))
                # with the cap: until that share of the coins is sold; without: until the cost is back
                and (self._cap_room(p) > int(p.tokens_bought_raw or 0) // 100 if capped
                     else (p.proceeds_usd or 0) < p.cost_usd)
                and int(p.tokens_raw) > 0 and not p.manual_sell_frac]
        self._up_seen = {k: v for k, v in self._up_seen.items() if k in {p.id for p in todo}}
        if not todo:
            return
        try:
            prices = dict(await self.x.token_prices(sorted({p.token_address for p in todo})) or {})
        except Exception as exc:
            log.warning("live: take-capital prices failed: %s", exc)
            prices = {}

        def worth(p: LivePosition, px: dict[str, float] | None) -> float | None:
            if not px or not px.get("usd"):
                return None
            return int(p.tokens_raw) / 10 ** int(px["decimals"]) * float(px["usd"]) + (p.proceeds_usd or 0)

        goals = {p.id: 1 + (self._capital_goal(p) or 0.0) / 100 for p in todo}
        unpriced = {p.token_address for p in todo if worth(p, prices.get(p.token_address)) is None}
        close = {p.token_address for p in todo if p.token_address not in unpriced
                 and worth(p, prices.get(p.token_address)) >= p.cost_usd * (1 + (goals[p.id] - 1) * self.s.live_take_capital_fast_from)}
        near = sorted(unpriced | close)
        # the Jupiter gate is shared with swaps: every check only when a position is close to its target,
        # otherwise (no DexScreener price yet) at most every 10 s
        wait = self.s.live_take_capital_check_seconds if close else 10.0
        if near and time.monotonic() - self._fast_at < wait:
            near = []
        if near and hasattr(self.x, "token_prices_fast"):
            self._fast_at = time.monotonic()
            try:
                prices.update(await self.x.token_prices_fast(near))     # fresher where it matters
            except Exception as exc:
                log.warning("live: take-capital fast prices failed: %s", exc)
        for p in todo:
            px = prices.get(p.token_address)
            total = worth(p, px)
            if total is None:
                continue
            goal = goals[p.id]
            value = total - (p.proceeds_usd or 0)
            if value <= 0 or total < p.cost_usd * goal:
                self._up_seen.pop(p.id, None)
                continue
            self._up_seen[p.id] = self._up_seen.get(p.id, 0) + 1
            strong = total >= p.cost_usd * goal * self.s.live_take_capital_strong
            if self._up_seen[p.id] < 2 and not strong:   # two checks in a row, unless far past the target
                continue
            self._up_seen.pop(p.id, None)
            if capped:
                # the user's rule: at the target, sell up to LIVE_TRIM_CAP_PCT of the coins (48%), what trims
                # already sold counts; the rest waits for the leader's full exit
                share = (self._cap_room(p) + 0.5) / int(p.tokens_raw)
            else:
                share = min((p.cost_usd - (p.proceeds_usd or 0)) / value, 1.0)
            share = min(share, 0.98)             # always keep a profit bag (>= 0.99 would sell everything)
            if await self._sell(session, p, share, "take_capital"):
                fills = [dict(f) for f in (p.fills or [])]
                fills[-1]["cost_at"] = round(p.cost_usd, 2)     # the entry this take-capital paid back
                p.fills = fills
            await session.commit()

    async def _quick_exits(self, session: AsyncSession) -> None:
        """Quick-exit wallets: sell the whole position at +TP / -SL (two readings in a row, one when far past)
        or after the time limit."""
        if not any(ld.quick_exit for ld in self.a.leaders.values()):
            return
        if time.monotonic() - self._quick_at < self.s.live_quick_check_seconds:
            return
        self._quick_at = time.monotonic()
        opened = [p for p in (await session.execute(select(LivePosition).where(
            LivePosition.status == "open", *self._mine()))).scalars().all()
            if self._quick(p) and int(p.tokens_raw) > 0 and not p.manual_sell_frac
            and not any(x.get("side") == "sell_failed" for x in (p.fills or []))]
        if not opened:
            return
        now = _now()
        for p in [p for p in opened if now - utc(p.opened_at) >= self._quick_rule(p)[2]]:
            await self._sell(session, p, 1.0, "quick_time")
            await session.commit()
        opened = [p for p in opened if p.status == "open" and now - utc(p.opened_at) < self._quick_rule(p)[2]]
        if not opened or not hasattr(self.x, "token_prices"):
            return

        def ratio(p: LivePosition, px: dict[str, float] | None) -> float | None:
            if not px or not px.get("usd") or not p.cost_usd:
                return None
            held = int(p.tokens_raw) / 10 ** int(px["decimals"]) * float(px["usd"])
            return (held + (p.proceeds_usd or 0)) / p.cost_usd

        # Jupiter's price first: DexScreener can lag minutes behind on a fast pump.fun token (2026-11-21: dca was
        # +90% while DexScreener still showed +15%). One call covers every quick position.
        mints = sorted({p.token_address for p in opened})
        prices: dict[str, dict[str, float]] = {}
        if hasattr(self.x, "token_prices_fast"):
            try:
                prices = dict(await self.x.token_prices_fast(mints) or {})
            except Exception as exc:
                log.warning("live: quick-exit prices failed: %s", exc)
        missing = [m for m in mints if m not in prices]
        if missing:
            try:
                prices.update(await self.x.token_prices(missing) or {})
            except Exception as exc:
                log.warning("live: quick-exit backup prices failed: %s", exc)
        for p in opened:
            tp, sl, _ = self._quick_rule(p)
            r = ratio(p, prices.get(p.token_address))
            if r is None or sl < r < tp:
                self._quick_seen.pop(p.id, None)
                continue
            self._quick_seen[p.id] = self._quick_seen.get(p.id, 0) + 1
            far = r >= 1 + (tp - 1) * self.s.live_take_capital_strong or r <= sl * 0.9
            if self._quick_seen[p.id] < 2 and not far:       # two readings in a row, unless far past
                continue
            self._quick_seen.pop(p.id, None)
            await self._sell(session, p, 1.0, "take_profit" if r >= tp else "stop_loss")
            await session.commit()

    async def _copy_stops(self, session: AsyncSession) -> None:
        """Positions copied from a wallet in the normal mode (not quick exit, not the owner's, not curve trades):
        sell everything once the price is LIVE_COPY_SL_PCT under our average entry. Two readings in a row, one
        when far past (like quick exit); the on-chain pool / Jupiter price first, DexScreener as a backup."""
        if time.monotonic() - self._copy_sl_at < self.s.live_quick_check_seconds:
            return
        self._copy_sl_at = time.monotonic()
        rows = [p for p in (await session.execute(select(LivePosition).where(
            LivePosition.status == "open", *self._mine()))).scalars().all()
            if int(p.tokens_raw or 0) > 0 and not p.manual_sell_frac and not p.hands_off
            and p.leader_wallet != MANUAL and not (p.leader_wallet or "").startswith("curve:")
            and not self._quick(p) and self._stop_for(p) is not None and not self._hold(p.token_address)
            and p.stop_pct is None and p.stop_price is None
            and not any(x.get("side") == "sell_failed" for x in (p.fills or []))]
        if not rows or not hasattr(self.x, "token_prices"):
            return
        mints = sorted({p.token_address for p in rows})
        prices: dict[str, dict[str, float]] = {}
        if hasattr(self.x, "token_prices_fast"):
            try:
                prices = dict(await self.x.token_prices_fast(mints) or {})
            except Exception as exc:
                log.warning("live: copy-stop prices failed: %s", exc)
        missing = [m for m in mints if m not in prices]
        if missing:
            try:
                prices.update(await self.x.token_prices(missing) or {})
            except Exception as exc:
                log.warning("live: copy-stop backup prices failed: %s", exc)
        for p in rows:
            px = prices.get(p.token_address)
            sl = self._stop_for(p)
            if sl is None or not px or not px.get("usd") or not p.cost_usd:
                continue
            bought = int(p.tokens_bought_raw or p.tokens_raw) / 10 ** int(px["decimals"])
            if bought <= 0:
                continue
            r = float(px["usd"]) / (p.cost_usd / bought)          # price now / our average entry price
            if r > 1 + sl / 100:
                self._copy_sl_seen.pop(p.id, None)
                continue
            self._copy_sl_seen[p.id] = self._copy_sl_seen.get(p.id, 0) + 1
            if self._copy_sl_seen[p.id] < 2 and r > (1 + sl / 100) * 0.9:
                continue                                         # two readings in a row, unless far past
            self._copy_sl_seen.pop(p.id, None)
            log.info("live[%s]: copy stop %s at %+.0f%% from entry", self.a.name, p.symbol, (r - 1) * 100)
            await self._sell(session, p, 1.0, "stop_loss")
            await session.commit()

    async def _wallet_exits(self, session: AsyncSession) -> None:
        """The wallet's own exits (Accounts page, user's request 2026-11-26), each on its own, first one wins: sell
        everything at full_exit_x times our entry, trail_pct % under the highest price since the buy, or after
        max_hours. Prices two readings in a row (one when far past), like the copy stop."""
        if time.monotonic() - self._wx_at < self.s.live_quick_check_seconds:
            return
        self._wx_at = time.monotonic()
        rows = [p for p in (await session.execute(select(LivePosition).where(
            LivePosition.status == "open", *self._mine()))).scalars().all()
            if int(p.tokens_raw or 0) > 0 and not p.manual_sell_frac and not p.hands_off
            and p.leader_wallet != MANUAL and not (p.leader_wallet or "").startswith("curve:")
            and not self._quick(p) and not self._hold(p.token_address)
            and not any(x.get("side") == "sell_failed" for x in (p.fills or []))
            and (ld := self._ld(p)) is not None and (ld.full_exit_x or ld.trail_pct or ld.max_hours)]
        if not rows:
            return
        now = _now()
        priced = []
        for p in rows:
            ld = self._ld(p)
            if ld.max_hours and now - utc(p.opened_at) >= timedelta(hours=ld.max_hours):
                log.info("live[%s]: %s time limit (%g h)", self.a.name, p.symbol, ld.max_hours)
                await self._sell(session, p, 1.0, "time_limit")
                await session.commit()
            elif ld.full_exit_x or ld.trail_pct:
                priced.append(p)
        if not priced or not hasattr(self.x, "token_prices"):
            return
        mints = sorted({p.token_address for p in priced})
        prices: dict[str, dict[str, float]] = {}
        if hasattr(self.x, "token_prices_fast"):
            try:
                prices = dict(await self.x.token_prices_fast(mints) or {})
            except Exception as exc:
                log.warning("live: wallet-exit prices failed: %s", exc)
        missing = [m for m in mints if m not in prices]
        if missing:
            try:
                prices.update(await self.x.token_prices(missing) or {})
            except Exception as exc:
                log.warning("live: wallet-exit backup prices failed: %s", exc)
        for p in priced:
            ld, px = self._ld(p), prices.get(p.token_address)
            if not px or not px.get("usd") or not p.cost_usd:
                continue
            usd = float(px["usd"])
            bought = int(p.tokens_bought_raw or p.tokens_raw) / 10 ** int(px["decimals"])
            if bought <= 0:
                continue
            entry = p.cost_usd / bought
            reason, far = None, False
            if ld.full_exit_x and usd >= entry * ld.full_exit_x:
                reason, far = "full_exit", usd >= entry * ld.full_exit_x * 1.1
            elif ld.trail_pct:
                if p.trail_peak is None or usd > p.trail_peak:
                    p.trail_peak = max(usd, entry)          # the high since the buy (kept across restarts)
                    await session.commit()
                line = p.trail_peak * (1 - ld.trail_pct / 100)
                if usd <= line:
                    reason, far = "trailing_stop", usd <= line * 0.9
            if reason is None:
                self._wx_seen.pop(p.id, None)
                continue
            self._wx_seen[p.id] = self._wx_seen.get(p.id, 0) + 1
            if self._wx_seen[p.id] < 2 and not far:
                continue                                     # two readings in a row, unless far past
            self._wx_seen.pop(p.id, None)
            log.info("live[%s]: %s %s at %.3gx entry", self.a.name, reason, p.symbol, usd / entry)
            await self._sell(session, p, 1.0, reason)
            await session.commit()

    async def _targets(self, session: AsyncSession) -> None:
        """Owner-set targets on single positions (/live): sell the chosen share at +target, everything at the stop.
        Two readings in a row, like quick exit; Jupiter's price first, DexScreener as a backup."""
        if time.monotonic() - self._target_at < self.s.live_quick_check_seconds:
            return
        self._target_at = time.monotonic()
        rows = [p for p in (await session.execute(select(LivePosition).where(
            LivePosition.status == "open", *self._mine(),
            or_(LivePosition.target_pct.is_not(None), LivePosition.stop_pct.is_not(None),
                LivePosition.target_price.is_not(None), LivePosition.stop_price.is_not(None))))).scalars().all()
            if int(p.tokens_raw) > 0 and not p.manual_sell_frac
            and not any(x.get("side") == "sell_failed" for x in (p.fills or []))]
        if not rows or not hasattr(self.x, "token_prices"):
            return
        mints = sorted({p.token_address for p in rows})
        prices: dict[str, dict[str, float]] = {}
        if hasattr(self.x, "token_prices_fast"):
            try:
                prices = dict(await self.x.token_prices_fast(mints) or {})
            except Exception as exc:
                log.warning("live: target prices failed: %s", exc)
        missing = [m for m in mints if m not in prices]
        if missing:
            try:
                prices.update(await self.x.token_prices(missing) or {})
            except Exception as exc:
                log.warning("live: target backup prices failed: %s", exc)
        for p in rows:
            px = prices.get(p.token_address)
            if not px or not px.get("usd") or not p.cost_usd:
                continue
            # price now vs our average entry price (cost / tokens bought): "+50%" means the coin is up 50%
            bought = int(p.tokens_bought_raw or p.tokens_raw) / 10 ** int(px["decimals"])
            if bought <= 0:
                continue
            now_px = float(px["usd"])
            r = now_px / (p.cost_usd / bought)
            hit = None
            if p.stop_pct is not None and r <= 1 + p.stop_pct / 100:
                hit = "stop"
            elif p.stop_price is not None and now_px <= p.stop_price:
                hit = "stop"
            elif p.target_pct is not None and r >= 1 + p.target_pct / 100:
                hit = "target"
            elif p.target_price is not None and now_px >= p.target_price:
                hit = "target"
            if hit is None:
                self._target_seen.pop(p.id, None)
                continue
            self._target_seen[p.id] = self._target_seen.get(p.id, 0) + 1
            if self._target_seen[p.id] < 2:
                continue
            self._target_seen.pop(p.id, None)
            share = 1.0 if hit == "stop" else (p.target_share or 1.0)
            if await self._sell(session, p, share, "your_target" if hit == "target" else "your_stop"):
                if hit == "target":
                    p.target_pct = p.target_price = p.target_share = None   # done; a stop, if set, stays
                else:
                    p.target_pct = p.target_price = p.target_share = p.stop_pct = p.stop_price = None
            await session.commit()

    async def _curve_skip(self, session: AsyncSession, mint: str, size: float | None = None) -> str | None:
        size = self.a.size_usd if size is None else size
        if await is_paused(session):
            return "paused (/live on to resume)"
        if self.a.paused:
            return f"account {self.a.name} paused"
        from app.risk import check_account_limits

        if bad := check_account_limits(size, self.a.max_open_usd, self.a.max_daily_loss_usd):
            return f"account {self.a.name} limits invalid ({bad})"     # fail closed: never buy without limits
        if mint in self.s.blocked_mints():
            return "token blocked"
        if (await session.execute(select(LivePosition.id).where(
                LivePosition.token_address == mint, LivePosition.status == "open", *self._mine()))).first():
            return "already holding"
        open_cost = (await session.execute(select(func.sum(LivePosition.cost_usd)).where(
            LivePosition.status == "open", *self._mine()))).scalar() or 0.0
        if not open_cost + size <= self.a.max_open_usd + 1e-6:
            return f"limit: ${open_cost:,.0f} already open (max ${self.a.max_open_usd:,.0f})"
        loss = await realized_24h(session, self.x.mode, self.a.name)
        if not loss > -self.a.max_daily_loss_usd:
            return f"daily loss limit hit (${loss:,.2f} in 24h)"
        if self.x.mode == "live":
            bal, px = await self.x.sol_balance(), await self.x.sol_price()
            if px and bal - self.s.live_sol_reserve < size / px:
                return f"not enough SOL ({bal:.3f})"
        return None

    async def _curve_security(self, sig: Any) -> str:
        """The security line for a curve alert (security_line); "" when nothing could be read."""
        try:
            check = getattr(self.x, "curve_security", None)
            top10, rug = await check(sig.mint) if check else (None, None)
            return security_line(getattr(sig, "facts", None), top10, rug)
        except Exception as exc:
            log.debug("curve security %s: %s", sig.mint[:8], exc)
            return ""

    async def _curve(self, session: AsyncSession) -> None:
        """Real buys of the account's curve rule (app/curve_live.py): the paper engine decided, we buy now at the
        account's entry size, capped at LIVE_CURVE_MAX_CHASE_PCT above the decision price. The position is
        hands-off: sold at the rule's exit level, at its stop (from our fill) or when its max hold runs out."""
        bots = self.a.curve_bots
        if not bots:
            self._curve_last = None
            return
        from app import curve_live

        if self._curve_last is None:                 # just switched on: from now on only
            self._curve_last = curve_live.last_id()
        sigs, self._curve_last = curve_live.take(self._curve_last, set(bots), self.s.live_curve_max_signal_age_s)
        for sig in sigs:
            strat = sig.strategy
            cfg = bots.get(strat)
            cfg = cfg if isinstance(cfg, dict) else {"size_usd": cfg}
            size = cfg.get("size_usd") or self.a.size_usd
            sym = sig.symbol or sig.mint[:6]
            sec = asyncio.ensure_future(self._curve_security(sig))      # runs beside the buy, for the alert
            try:
                why = await self._curve_skip(session, sig.mint, size)
                sol_usd = await self.x.sol_price()
            except Exception as exc:
                why = f"checks failed: {exc}"
            if why:
                log.info("live[%s]: curve %s skip %s (%s)", self.a.name, strat, sym, why)
                if why.startswith(("not enough SOL", "daily loss", "limit:")):
                    key = "curve " + why.split(" ")[0]
                    if time.monotonic() - self._said.get(key, -1e9) >= 6 * 3600:
                        self._said[key] = time.monotonic()
                        await self.notify(f"{self._tag()} ⏸ curve {strat}: skipped ${sym} ({why})"
                                          f"{await sec}{_ca(sig.mint)}")
                if not sec.done():
                    sec.cancel()
                continue
            decision_usd = sig.px_sol * sol_usd
            max_price = decision_usd * (1 + self.s.live_curve_max_chase_pct / 100)
            fast = _FAST.set(self.s.live_curve_fast)
            try:
                f = await self.x.buy(sig.mint, size, max_price=max_price)
            except (ChaseError, StopRefused) as exc:
                log.info("live[%s]: curve %s skip %s (%s)", self.a.name, strat, sym, exc)
                sec.cancel()
                continue
            except Exception as exc:
                log.warning("live[%s]: curve %s buy %s failed: %s", self.a.name, strat, sym, exc)
                await self.notify(f"{self._tag()} ❌ curve {strat}: buy ${sym} failed: {str(exc)[:160]}"
                                  f"{await sec}{_ca(sig.mint)}")
                continue
            finally:
                _FAST.reset(fast)
            now = _now()
            # the owner's exit for this bot (Live -> Curve bots): another curve level, and / or a profit % from
            # our fill; the position sells at whichever comes first
            exit_at = cfg.get("exit_at")
            ratio = curve_live.price_ratio(sig.progress, exit_at) if exit_at else sig.target_ratio
            target = decision_usd * ratio if ratio else None
            tp_pct = cfg.get("tp_pct")
            pos = LivePosition(
                mode=self.x.mode, account=self.a.name, token_address=sig.mint, symbol=sym[:60],
                leader_wallet=f"curve:{strat}"[:64], leader_trade_id=0, status="open", cost_usd=f.usd,
                sol_spent=f.sol, tokens_raw=str(f.tokens_raw), tokens_bought_raw=str(f.tokens_raw),
                buy_signature=f.signature, hands_off=True, target_price=target, target_share=1.0,
                target_pct=tp_pct, stop_pct=sig.sl_pct, sell_by=now + timedelta(seconds=sig.max_hold_s),
                trail_pct=sig.trail_pct if not exit_at else None,
                trail_from=decision_usd * sig.grad_ratio if sig.trail_pct and sig.grad_ratio and not exit_at else None,
                fills=[{"side": "buy", "sig": f.signature, "sol": f.sol, "tokens_raw": str(f.tokens_raw),
                        "usd": round(f.usd, 2), "at": now.isoformat(), "curve": strat, "why": sig.why,
                        "late_s": round(time.monotonic() - sig.at, 1),
                        "timing": getattr(f, "timing", None) or {}}])
            session.add(pos)
            await session.commit()
            log.info("live[%s]: curve %s BUY %s for %.4f SOL ($%.2f) %s", self.a.name, strat, sym, f.sol, f.usd,
                     f.signature)
            await self.notify(f"{self._tag()} 📈 curve {strat}: bought ${sym} for {f.sol:.4f} SOL (${f.usd:,.2f})\n"
                              f"{sig.why} · "
                              + (f"sell at ${target:.6g}" if target else
                                 f"ride graduation, then {sig.trail_pct:g}% under the high" if sig.trail_pct else "")
                              + f"{f' or +{tp_pct:g}%' if tp_pct else ''} "
                              f"or {sig.sl_pct:+.0f}% or after "
                              f"{sig.max_hold_s / 60:.0f} min"
                              f"{await sec}\n"
                              f"{_ca(sig.mint)}\n{self._tx(f.signature)}")

    async def _curve_exits(self, session: AsyncSession) -> None:
        """Real curve positions: stop and exit level checked on every step against the paper engine's own
        bonding-curve price (exact, on-chain, updated on every trade: one reading is enough, no Jupiter call).
        The paper engine also wakes this engine the moment a held coin crosses a line. Off the curve
        (graduated, or no fresh price) the normal checks in _targets take over."""
        from app import curve_live

        if not self.s.live_curve_fast:
            return
        rows = [p for p in (await session.execute(select(LivePosition).where(
            LivePosition.status == "open", *self._mine(), LivePosition.leader_wallet.like("curve:%")))).scalars().all()
            if int(p.tokens_raw or 0) > 0 and not p.manual_sell_frac
            and not any(x.get("side") == "sell_failed" for x in (p.fills or []))]
        curve_live.unwatch(self.a.name, {p.token_address for p in rows})
        if not rows:
            return
        try:
            sol_usd = await self.x.sol_price()
        except Exception:
            return
        if not sol_usd:
            return
        for p in rows:
            mint = p.token_address
            try:
                dec = await self.x.decimals(mint) if hasattr(self.x, "decimals") else 6
            except Exception:
                dec = 6 if mint.endswith("pump") else None
            bought = int(p.tokens_bought_raw or p.tokens_raw) / 10 ** dec if dec is not None else 0
            if bought <= 0 or not p.cost_usd:
                continue
            stop_usd = None
            if p.stop_pct is not None:
                stop_usd = p.cost_usd / bought * (1 + p.stop_pct / 100)
            if p.stop_price is not None:
                stop_usd = max(stop_usd or 0.0, p.stop_price)
            targets = [t for t in (p.target_price, None if p.target_pct is None
                                   else p.cost_usd / bought * (1 + p.target_pct / 100)) if t is not None]
            target_usd = min(targets) if targets else None          # whichever comes first
            curve_live.watch_exit(mint, self.a.name, stop_usd / sol_usd if stop_usd else None,
                                  target_usd / sol_usd if target_usd else None)
            px = curve_live.price(mint)
            if px is None:
                continue
            now_usd = px * sol_usd
            hit = ("stop" if stop_usd is not None and now_usd <= stop_usd
                   else "target" if target_usd is not None and now_usd >= target_usd else None)
            if hit is None:
                continue
            log.info("live[%s]: curve exit %s: %s at $%.6g (curve price)", self.a.name, p.symbol, hit, now_usd)
            share = 1.0 if hit == "stop" else (p.target_share or 1.0)
            if await self._sell(session, p, share, "your_target" if hit == "target" else "your_stop"):
                if hit == "target":
                    p.target_pct = p.target_price = p.target_share = None
                else:
                    p.target_pct = p.target_price = p.target_share = p.stop_pct = p.stop_price = None
            await session.commit()

    async def _trails(self, session: AsyncSession) -> None:
        """Curve trades that ride graduation: once the price reaches the graduation price (trail_from), follow the
        high and sell everything trail_pct % under it. Price: the curve (paper engine) while on it, then the
        PumpSwap pool / Jupiter. The stop and the time limit stay as they are."""
        from app import curve_live

        rows = [p for p in (await session.execute(select(LivePosition).where(
            LivePosition.status == "open", *self._mine(), LivePosition.trail_pct.is_not(None)))).scalars().all()
            if int(p.tokens_raw or 0) > 0 and not p.manual_sell_frac
            and not any(x.get("side") == "sell_failed" for x in (p.fills or []))]
        if not rows or not hasattr(self.x, "token_prices"):
            return
        prices: dict[str, dict[str, float]] = {}
        need = [p.token_address for p in rows if curve_live.price(p.token_address) is None]
        if need:
            try:
                fast = getattr(self.x, "token_prices_fast", None)
                prices = dict(await (fast or self.x.token_prices)(sorted(set(need))) or {})
            except Exception as exc:
                log.warning("live: trail prices failed: %s", exc)
        try:
            sol_usd = await self.x.sol_price()
        except Exception:
            sol_usd = None
        for p in rows:
            cpx = curve_live.price(p.token_address)
            now_usd = cpx * sol_usd if cpx and sol_usd else (prices.get(p.token_address) or {}).get("usd")
            if not now_usd:
                continue
            if p.trail_peak is None and (p.trail_from is None or now_usd >= p.trail_from):
                p.trail_peak = now_usd                       # graduated: the trail starts here
                log.info("live[%s]: %s trail on at $%.6g", self.a.name, p.symbol, now_usd)
            if p.trail_peak is None:
                continue
            if now_usd > p.trail_peak:
                p.trail_peak = now_usd
            elif now_usd <= p.trail_peak * (1 - p.trail_pct / 100):
                log.info("live[%s]: %s trailing stop at $%.6g (high $%.6g)", self.a.name, p.symbol, now_usd,
                         p.trail_peak)
                if await self._sell(session, p, 1.0, "trailing_stop"):
                    p.target_pct = p.target_price = p.target_share = p.stop_pct = p.stop_price = None
                    p.trail_pct = None
            await session.commit()

    async def _publish_prices(self, session: AsyncSession) -> None:
        """Every second: the exact price of the pump coins this account holds (bonding curve from the paper engine,
        else the on-chain pool feed) for the /live page, which otherwise only has DexScreener's lagging one."""
        if self.x.mode != "live" or time.monotonic() - getattr(self, "_px_at", 0.0) < 1.0:
            return
        self._px_at = time.monotonic()
        from app import curve_live, live_prices, pool_prices

        mints = sorted({m for (m,) in (await session.execute(select(LivePosition.token_address).where(
            LivePosition.status == "open", *self._mine()))).all() if m and m.endswith("pump")})
        if not mints:
            return
        if pool_prices.POOL is not None:
            pool_prices.POOL.request([m for m in mints if curve_live.price(m) is None])
        found = {}
        for m in mints:
            sol = curve_live.price(m) or (pool_prices.POOL.price_sol(m) if pool_prices.POOL is not None else None)
            if sol:
                found[m] = sol
        if not found:
            return
        try:
            sol_usd = await self.x.sol_price()
            await live_prices.publish({m: s * sol_usd for m, s in found.items()})
        except Exception as exc:
            log.debug("live: publishing prices failed: %s", exc)

    async def _sell_by(self, session: AsyncSession) -> None:
        """Positions with a time limit (curve trades): sell everything once it has passed."""
        now = _now()
        rows = (await session.execute(select(LivePosition).where(
            LivePosition.status == "open", *self._mine(), LivePosition.sell_by.is_not(None),
            LivePosition.sell_by <= now))).scalars().all()
        for p in rows:
            if int(p.tokens_raw or 0) <= 0 or p.manual_sell_frac \
                    or any(x.get("side") == "sell_failed" for x in (p.fills or [])):
                continue
            if await self._sell(session, p, 1.0, "quick_time"):
                p.target_pct = p.target_price = p.target_share = p.stop_pct = p.stop_price = None
            await session.commit()

    async def _orders(self, session: AsyncSession) -> None:
        """The owner's price orders: buy once the price reaches the trigger (app/orders.py)."""
        from app.orders import check_orders

        await check_orders(self, session)

    async def _housekeeping(self, session: AsyncSession) -> None:
        """Book hand sales; take the capital out at the target; retry failed sells; sell after max hold."""
        # a copied wallet just traded (WebSocket watcher): stop here, the next step takes it first
        for part in (self._curve, self._curve_exits, self._trails, self._publish_prices, self._reconcile, self._adopt_hand_buys, self._take_capital, self._quick_exits, self._copy_stops, self._wallet_exits,
                     self._targets, self._sell_by, self._orders):
            if self.wake is not None and self.wake.is_set():
                return
            await part(session)
        if self.wake is not None and self.wake.is_set():
            return
        opened = (await session.execute(select(LivePosition).where(
            LivePosition.status == "open", *self._mine()))).scalars().all()
        for pos in opened:
            if pos.manual_sell_frac:
                share, pos.manual_sell_frac = pos.manual_sell_frac, None
                await session.commit()        # clear first: a crash never repeats a manual sell
                await self._sell(session, pos, share, "manual")
                await session.commit()
                continue
            failed = [x for x in (pos.fills or []) if x.get("side") == "sell_failed"]
            if failed and len(failed) < MAX_SELL_ATTEMPTS:
                last = failed[-1]
                await self._sell(session, pos, float(last.get("share", 1.0)), last.get("reason", "retry"))
                await session.commit()
                continue
            age = _now() - utc(pos.opened_at)
            if (age >= timedelta(hours=self.a.max_hold_hours or self.s.live_max_hold_hours)
                    and not failed and not self._hold(pos.token_address) and pos.leader_wallet != MANUAL
                    and not pos.hands_off):
                await self._sell(session, pos, 1.0, "max_hold")
                await session.commit()
                continue
            stop = self.s.live_time_stop_minutes
            if (stop and age >= timedelta(minutes=stop) and not failed and not self._capital_back(pos)
                    and not self._hold(pos.token_address) and pos.leader_wallet != MANUAL and not pos.hands_off):
                # its capital never came back: the trades that sit for hours are where the losses gathered
                await self._sell(session, pos, 1.0, "time_stop")
                await session.commit()

    @staticmethod
    def _tx(sig: str) -> str:
        return "(simulated, nothing sent)" if sig.startswith("dry-") else f"https://solscan.io/tx/{sig}"


async def live_status(session: AsyncSession, settings: Settings | None = None) -> dict[str, Any]:
    """Status of every trading account. Pausing applies to all accounts."""
    s = settings or get_settings()
    mode = s.live_mode if s.live_mode in ("dry", "live") else "off"
    from app.accounts import rows as account_rows, to_account

    accounts = []
    for r in await account_rows(session, s):
        a = to_account(r, s, None)
        amode = "dry" if a.dry and mode != "off" else mode
        rows = (await session.execute(select(LivePosition).where(LivePosition.mode == amode, _acct(a.name))
                                      .order_by(LivePosition.opened_at.desc()).limit(200))).scalars().all()
        closed = [r for r in rows if r.status == "closed"]
        opened = [r for r in rows if r.status == "open"]
        accounts.append({
            "name": a.name, "active": r.enabled and (amode == "dry" or bool(r.key_enc) or (r.key_source == "env" and any(
                e.name == a.name and e.private_key for e in accounts_from_settings(s)))),
            "paused": a.paused, "enabled": r.enabled,
            "pubkey": await _get(session, _key(PUBKEY, a.name)) or r.pubkey, "wallets": a.wallets,
            "size_usd": a.size_usd, "max_open_usd": a.max_open_usd, "max_daily_loss_usd": a.max_daily_loss_usd,
            "open": opened, "closed": closed, "failed": [r for r in rows if r.status == "failed"],
            "open_cost_usd": sum(r.cost_usd for r in opened),
            "realized_usd": sum(r.pnl_usd or 0 for r in closed),
            "realized_24h": await realized_24h(session, amode, a.name), "dry_run": a.dry,
        })
    return {"mode": mode, "paused": await is_paused(session), "accounts": accounts}


class LiveTrader:
    def __init__(self, settings: Settings | None = None) -> None:
        self.s = settings or get_settings()

    async def _send_to(self, chat_id: str, text: str) -> None:
        if not self.s.telegram_bot_token:
            return
        async with httpx.AsyncClient(timeout=15) as c:
            await c.post(f"https://api.telegram.org/bot{self.s.telegram_bot_token}/sendMessage",
                         json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True})

    async def _telegram(self, text: str) -> None:
        if not (self.s.telegram_bot_token and self.s.telegram_chat_id):
            return
        try:
            from app.db import SessionLocal
            from app.tg_prefs import get_prefs, live_kind

            async with SessionLocal() as session:          # the operator's switches on /admin
                prefs = await get_prefs(session, self.s.telegram_signal_alerts)
            if not prefs.get(live_kind(text), True):
                return
        except Exception:
            log.warning("live: telegram prefs unavailable; sending", exc_info=True)
        try:
            async with httpx.AsyncClient(timeout=15) as c:
                await c.post(f"https://api.telegram.org/bot{self.s.telegram_bot_token}/sendMessage",
                             json={"chat_id": self.s.telegram_chat_id, "text": text,
                                   "disable_web_page_preview": True})
        except Exception:
            log.warning("live: telegram notify failed", exc_info=True)

    async def run_forever(self) -> None:
        """Run one engine per enabled account from the trading_accounts table and pick up edits made on the
        /accounts page every LIVE_ACCOUNTS_RELOAD_SECONDS, without a restart."""
        from app.accounts import ensure_tracked, load_accounts
        from app.db import SessionLocal

        mode = self.s.live_mode
        if mode not in ("dry", "live"):
            log.info("Live copy trading off (LIVE_MODE=%s)", mode)
            return
        self._screener = None
        if self.s.live_screen_enabled:
            from app.screen import TokenScreener

            self._screener = TokenScreener(self.s)
        if self.s.live_pump_prices and self.s.pumpportal_api_key:
            from app import pump_prices

            pump_prices.PUMP = pump_prices.PumpPrices(self.s)
            self._pump_task = asyncio.create_task(pump_prices.PUMP.run_forever())
            log.info("PumpPortal prices on (max %d coins at once)", self.s.live_pump_prices_max_coins)
        if str(self.s.live_quote_check or "off").lower() != "off":
            from app import quote_check

            quote_check.CHECKER = quote_check.QuoteChecker(self.s, httpx.AsyncClient(
                timeout=httpx.Timeout(10.0), headers={"User-Agent": "alpha-scanner/0.1"}))
            log.info("Independent quote check: %s", self.s.live_quote_check)
        if self.s.live_pool_prices and self.s.live_rpc_url:
            from app import pool_prices

            pool_prices.POOL = pool_prices.PoolPrices(self.s)
            self._pool_task = asyncio.create_task(pool_prices.POOL.run_forever())
            log.info("On-chain pool prices on (max %d coins at once)", self.s.live_pool_prices_max_coins)
        running: dict[str, tuple[asyncio.Task, str | None, CopyEngine]] = {}
        said: set[str] = set()                 # idle notices already sent
        holder = lease_holder_id()
        leased = False
        fast: tuple[asyncio.Task, frozenset[str]] | None = None
        try:
            while True:
                try:
                    async with SessionLocal() as session:
                        got = await hold_lease(session, "live-trader", holder)
                except Exception:
                    log.exception("live: lease check failed")
                    got = False
                if not got:
                    # another worker trades these wallets (or the database is unreachable): stop ours, never both
                    if running or leased:
                        log.error("live: lease lost or held by another worker: stopping all engines")
                    for task, _, _ in running.values():
                        task.cancel()
                    running.clear()
                    leased = False
                    await asyncio.sleep(min(self.s.live_accounts_reload_seconds, LEASE_TTL_S / 4))
                    continue
                if not leased:
                    log.info("live: trading lease taken (%s)", holder)
                    leased = True
                try:
                    async with SessionLocal() as session:
                        accounts = await load_accounts(session, self.s)
                        await ensure_tracked(session, sorted({w for a in accounts for w in a.wallets}))
                        await session.commit()
                except Exception:
                    log.exception("live: loading accounts failed")
                    accounts = None
                if accounts is not None:
                    fast = await self._sync(accounts, mode, running, said, fast)
                await asyncio.sleep(min(self.s.live_accounts_reload_seconds, LEASE_TTL_S / 4))
        finally:
            for task, _, _ in running.values():
                task.cancel()
            if fast:
                fast[0].cancel()
            if leased:
                # hand the lease back on a clean stop, so the next worker (a redeploy) trades at once instead
                # of waiting for it to expire
                try:
                    async with SessionLocal() as session:
                        await release_lease(session, "live-trader", holder)
                except Exception:
                    log.warning("live: lease not released (it expires on its own)", exc_info=True)

    async def _sync(self, accounts: list[Account], mode: str, running: dict, said: set, fast):
        want = {a.name: a for a in accounts}
        for a in accounts:
            if a.dry:
                a.private_key = None               # never a key on a dry-run account, whatever loaded it
        for name in list(running):
            task, key, eng = running[name]
            a = want.get(name)
            if a is None or a.private_key != key or task.done() or eng.x.mode != ("dry" if a.dry else mode):
                task.cancel()
                running.pop(name)
                if a is None:
                    log.info("live[%s]: account disabled, engine stopped", name)
                    await self._telegram(f"⏹ Copy account [{name}] stopped (disabled on the accounts page).")
            else:
                eng.update(a)
        for name, a in want.items():
            if name in running:
                continue
            amode = "dry" if a.dry else mode           # a dry-run account simulates even in live mode
            env = "LIVE_PRIVATE_KEY" if name == "main" else f"LIVE_PRIVATE_KEY_{name.upper()}"
            if not a.wallets and f"nowallets:{name}" not in said:
                # no copied wallets: still run its engine, which books hand sales, runs the owner's targets / stops
                # and the page's Sell button on the positions it holds (2026-11-23: a sale in Phantom on such an
                # account was never booked because its engine never started)
                log.info("live[%s]: no wallets to copy; managing its own positions only", name)
                said.add(f"nowallets:{name}")
            if amode == "live" and not a.private_key:
                if name not in said:
                    log.warning("live[%s]: no private key, account idle", name)
                    await self._telegram(f"⏸ Copy account [{name}] is idle: no private key ({env} on the server, "
                                         f"or the account's stored key can't be decrypted).")
                    said.add(name)
                continue
            try:
                x = JupiterExecutor(self.s, live=(amode == "live"), private_key=a.private_key)
            except Exception as exc:
                if name not in said:
                    log.error("live[%s]: bad private key (%s)", name, type(exc).__name__)
                    await self._telegram(f"❌ Copy account [{name}]: the private key is not a valid Solana key.")
                    said.add(name)
                continue
            said.discard(name)
            eng = CopyEngine(x, self.s, notify=self._telegram, account=a, screener=self._screener,
                             send_to=self._send_to)
            running[name] = (asyncio.create_task(self._run_account(a, x, amode, eng)), a.private_key, eng)
        wallets = frozenset(w for name in running for w in want[name].wallets)
        if self.s.live_fast_detection and self.s.live_rpc_url and (fast is None or fast[1] != wallets
                                                                   or fast[0].done()):
            if fast:
                fast[0].cancel()
            fast = None
            if wallets:
                from app.fast_watch import FastWatcher

                fast = (asyncio.create_task(FastWatcher(sorted(wallets), self.s).run_forever()), wallets)
        return fast

    async def _run_account(self, a: Account, x: JupiterExecutor, mode: str, engine: CopyEngine) -> None:
        from app.db import SessionLocal

        async with SessionLocal() as session:
            if x.pubkey:
                await _put(session, _key(PUBKEY, a.name), x.pubkey)
            await session.commit()
        log.info("Live copy trading started: account=%s mode=%s wallet=%s copying=%s $%.0f/trade max $%.0f open",
                 a.name, mode, x.pubkey, ",".join(a.wallets), a.size_usd, a.max_open_usd)
        await self._telegram(f"{engine._tag()} copy trading started\nCopying: {', '.join(a.wallets)}\n"
                             f"${a.size_usd:.0f} per buy · max ${a.max_open_usd:.0f} open · "
                             f"pause after ${a.max_daily_loss_usd:.0f} loss/24h"
                             + (f"\nTrading wallet: {x.pubkey}" if x.pubkey else ""))
        from app.fast_watch import WAKE

        wake = asyncio.Event()
        engine.wake = wake
        WAKE.append(wake)
        try:
            while True:
                t0 = time.monotonic()
                wake.clear()
                try:
                    async with SessionLocal() as session:
                        await engine.step(session)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("live[%s] step failed", a.name)
                # next tick, or at once when the WebSocket watcher records a copied trade
                try:
                    await asyncio.wait_for(wake.wait(),
                                           timeout=max(self.s.live_interval_seconds - (time.monotonic() - t0), 0.5))
                except asyncio.TimeoutError:
                    pass
        finally:
            WAKE.remove(wake)
            await x.close()
