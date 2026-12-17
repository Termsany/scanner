"""Paper trades in new pump.fun coins on a custom pair: coins whose bonding curve is priced in something other than
SOL, e.g. tokenized stocks (Nvidia, SpaceX... via xStocks / Backpack), wrapped BTC / ETH, metals, or another pump
coin (BCAT...). Simulated only: no keys, no transactions, no money.

Question it answers (user's request 2026-12-14): if we bought PAIR_SIZE_USD of every such coin right at its launch,
only when we could sell it back, would it make money after fees, slippage and the swap into / out of the quote?

pump.fun "custom pairs" (live since 2026-09-09): `create_v2` with a quote mint. The bonding curve account stores it
(`quote_mint`, Pubkey::default() for SOL) and its `depth` (0 = a listed quote such as a stock or BTC, 1+ = the quote
is itself a pump coin). Layout: pump-fun/pump-public-docs, idl/pump.json.

Feed: PumpPortal's free `subscribeNewToken` (every new pump coin). Its create message does not say which quote the
coin uses, so each new coin's bonding curve is read over our RPC (getMultipleAccounts, every new coin of the last
second in one call) and the SOL-paired ones are dropped. Prices: the curve accounts of the coins we hold are polled
over the same RPC (no WebSocket subscription needed, so any RPC works); the quote's USD price from Jupiter.

Before a buy, all of these must pass, otherwise the coin is skipped (the reason is counted and logged):
  can we sell it?  the coin's mint has no mint authority and no freeze authority, and no Token-2022 extension that
                   can block or tax a sell (transfer hook, transfer fee, permanent delegate, non-transferable,
                   frozen by default, pausable). The quote must be transferable too: not paused, not frozen by
                   default, no transfer hook, and the curve's own quote account not frozen. The quote needs a
                   Jupiter USD price (otherwise the quote we get back can't be turned into dollars).
  curve            not complete, not a mayhem coin, depth <= PAIR_MAX_DEPTH.
  launch           at our read, at most PAIR_MAX_LAUNCH_PCT of the supply already bought (dev buy + bundle).
  creator          not more than PAIR_MAX_CREATOR_LAUNCHES coins from the same creator in 24 h (serial launchers).
  metadata host    not one of the bundler launch tools whose coins were dumped (same list as app/curve.py).
Not done: a simulated sell transaction (it needs a wallet that holds the coin); the checks above read the same
accounts the pump program uses for a sell.

Strategies (one per kind of quote, to compare them on /paper; the quote's symbol is in each trade's trigger):
  pair_stock   quote is a tokenized stock (ticker like NVDAx / NVDAon, or "stock" / "tokenized" in its name)
  pair_crypto  any other listed quote: wrapped BTC / ETH, metals, PUMP... (stablecoin pairs are skipped)
  pair_meme    quote is another pump coin (depth >= 1)
Fill: PAIR_LATENCY_S after we decided, at the curve's reserves then (constant-product math for our size, so the
price impact is in), paying the pump fee (protocol + the coin's creator fee), the quote's own transfer fee and
PAIR_SWAP_COST_PCT to swap USD -> quote (and again quote -> USD on the way out). Exits: take profit / stop loss on
the USD market price (it moves with the quote too), max hold, and graduation (sold at the last curve price minus
PAIR_GRAD_EXIT_EXTRA_PCT). Open trades survive a restart (their curve and size are kept in `features`).
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import logging
import struct
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx
from sqlalchemy import select

from app.config import Settings, get_settings
from app.models import Chain, PaperPosition
from app.solana_pda import TOKEN_2022_PROGRAM, associated_token_address, b58encode

log = logging.getLogger("pair_curve")

FEED_URL = "wss://pumpportal.fun/api/data"
PAIR_STRATEGIES = ("pair_stock", "pair_crypto", "pair_meme")
KIND_STRATEGY = {"stock": "pair_stock", "crypto": "pair_crypto", "meme": "pair_meme"}
DEFAULT_KEY = "11111111111111111111111111111111"
WSOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
STABLE_SYMBOLS = {"USDC", "USDT", "USD1", "PYUSD", "USDG", "USDS", "FDUSD", "USDE", "DAI", "EURC"}
REAL_TOKENS_START = 793_100_000.0     # sellable tokens on a fresh curve (6 decimals)
TOTAL_SUPPLY = 1_000_000_000.0
BUNDLER_HOSTS = ("meta.thecompanysol.fun", "ipfs2.extraction.live")   # app/curve.py curve_fast34_mom2
STOCK_WORDS = ("XSTOCK", "STOCK", "SHARES", "TOKENIZED", "BACKED", "BACKPACK", "ONDO", "ETF", "S&P")
# a tokenized stock's ticker: NVDAx (xStocks), NVDAon (Ondo)
STOCK_SYMBOL = re.compile(r"^[A-Z][A-Z.]{0,5}(x|on)$")


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---- account layouts --------------------------------------------------------------------------------------------

def _key(raw: bytes, off: int) -> str:
    return b58encode(raw[off:off + 32])


def parse_curve(raw: bytes) -> dict[str, Any] | None:
    """pump BondingCurve: 8-byte discriminator, u64 virtual token / virtual quote / real token / real quote
    reserves, total supply, bool complete, creator, mayhem, cashback, quote_mint (83..115), creator_fee_bps,
    can_edit, holder_reward, creator_fee, protocol_fees, depth (141), ... tax_exempt_creator (174..206).
    Older (shorter) accounts read the missing fields as zero."""
    if len(raw) < 49:
        return None
    v_tok, v_q, r_tok, r_q, supply = struct.unpack_from("<5Q", raw, 8)
    raw = raw.ljust(206, b"\0")
    quote = _key(raw, 83)
    tax_exempt = _key(raw, 174)
    creator = _key(raw, 49)
    return {"v_tok": v_tok, "v_quote": v_q, "r_tok": r_tok, "r_quote": r_q, "supply": supply,
            "complete": bool(raw[48]), "creator": tax_exempt if tax_exempt != DEFAULT_KEY else creator,
            "mayhem": bool(raw[81]), "quote_mint": None if quote in (DEFAULT_KEY, WSOL) else quote,
            "creator_fee_bps": struct.unpack_from("<Q", raw, 115)[0], "depth": raw[141]}


def _coption_key(raw: bytes, off: int) -> str | None:
    tag = struct.unpack_from("<I", raw, off)[0]
    return _key(raw, off + 4) if tag == 1 else None


def _nonzero(raw: bytes, off: int) -> str | None:
    k = raw[off:off + 32]
    return b58encode(k) if len(k) == 32 and any(k) else None


def parse_mint(raw: bytes, owner: str) -> dict[str, Any] | None:
    """SPL / Token-2022 mint: mint authority (COption), supply, decimals, initialized, freeze authority; Token-2022
    extensions as TLV after the account-type byte at 165. Only the extensions that matter for selling are read."""
    if len(raw) < 82:
        return None
    m: dict[str, Any] = {"program": owner, "mint_authority": _coption_key(raw, 0), "decimals": raw[44],
                         "freeze_authority": _coption_key(raw, 46), "ext": {}}
    if owner == TOKEN_2022_PROGRAM and len(raw) > 166 and raw[165] == 1:
        off = 166
        while off + 4 <= len(raw):
            etype, elen = struct.unpack_from("<HH", raw, off)
            data = raw[off + 4:off + 4 + elen]
            off += 4 + elen
            if etype == 0:
                break
            ext = m["ext"]
            if etype == 1 and len(data) >= 108:          # TransferFeeConfig
                ext["transfer_fee_bps"] = max(struct.unpack_from("<H", data, 88)[0],
                                              struct.unpack_from("<H", data, 106)[0])
                ext["transfer_fee_authority"] = _nonzero(data, 0)
            elif etype == 6 and data:                    # DefaultAccountState
                ext["default_frozen"] = data[0] == 2
            elif etype == 9:                             # NonTransferable
                ext["non_transferable"] = True
            elif etype == 12 and len(data) >= 32:        # PermanentDelegate
                ext["permanent_delegate"] = _nonzero(data, 0)
            elif etype == 14 and len(data) >= 64:        # TransferHook
                ext["transfer_hook"] = _nonzero(data, 32)
            elif etype == 26 and len(data) >= 33:        # Pausable
                ext["pause_authority"] = _nonzero(data, 0)
                ext["paused"] = bool(data[32])
            elif etype == 19 and len(data) >= 72:        # TokenMetadata: update authority, mint, name, symbol, uri
                try:
                    n = struct.unpack_from("<I", data, 64)[0]
                    name = data[68:68 + n].decode("utf-8", "replace")
                    k = struct.unpack_from("<I", data, 68 + n)[0]
                    m["symbol"] = data[72 + n:72 + n + k].decode("utf-8", "replace").strip("\0 ")[:20]
                    m["name"] = name.strip("\0 ")[:60]
                except struct.error:
                    pass
    return m


def coin_problems(m: dict[str, Any] | None) -> list[str]:
    """Why we might not be able to sell the coin itself (empty = fine)."""
    if m is None:
        return ["coin mint unreadable"]
    e, out = m["ext"], []
    if m["mint_authority"]:
        out.append("mint authority")
    if m["freeze_authority"]:
        out.append("freeze authority")
    if e.get("transfer_fee_bps") or e.get("transfer_fee_authority"):
        out.append("transfer fee")
    if e.get("transfer_hook"):
        out.append("transfer hook")
    if e.get("permanent_delegate"):
        out.append("permanent delegate")
    if e.get("non_transferable"):
        out.append("non-transferable")
    if e.get("default_frozen"):
        out.append("frozen by default")
    if e.get("pause_authority") or e.get("paused"):
        out.append("pausable")
    return out


def quote_problems(m: dict[str, Any] | None) -> list[str]:
    """Why the quote might not move (empty = fine). Issuer controls on tokenized stocks (freeze authority, permanent
    delegate) are normal for them and are only recorded, not refused."""
    if m is None:
        return ["quote mint unreadable"]
    e, out = m["ext"], []
    if e.get("paused"):
        out.append("quote paused")
    if e.get("non_transferable"):
        out.append("quote non-transferable")
    if e.get("default_frozen"):
        out.append("quote frozen by default")
    if e.get("transfer_hook"):
        out.append("quote transfer hook")
    return out


def token_account_frozen(raw: bytes | None) -> bool:
    """SPL token account: state byte at 108 (1 initialized, 2 frozen)."""
    return bool(raw) and len(raw) > 108 and raw[108] == 2


def classify_quote(symbol: str, name: str, depth: int) -> str:
    if depth >= 1:
        return "meme"
    if symbol.upper() in STABLE_SYMBOLS:
        return "stable"
    text = f"{symbol} {name}".upper()
    if STOCK_SYMBOL.match(symbol) or any(w in text for w in STOCK_WORDS):
        return "stock"
    return "crypto"        # BTC / ETH / metals / PUMP and other listed crypto (2026-12-14: PUMP was read as a stock)


def buy_tokens(v_tok: float, v_quote: float, quote_in: float) -> float:
    """Tokens out of a constant-product curve for quote_in (all in human units, fee already taken)."""
    return v_tok * quote_in / (v_quote + quote_in) if quote_in > 0 else 0.0


def sell_quote(v_tok: float, v_quote: float, tokens: float) -> float:
    return v_quote * tokens / (v_tok + tokens) if tokens > 0 else 0.0


# ---- state ---------------------------------------------------------------------------------------------------------

@dataclass
class Held:
    """A coin we decided to buy (pending) or hold, on paper."""
    strategy: str
    mint: str
    symbol: str
    curve: str
    quote: str
    quote_symbol: str
    kind: str
    qdec: int
    fee_pct: float                      # pump fee (protocol + creator) + the quote's transfer fee, each way
    decided: float                      # monotonic
    why: str
    features: dict[str, Any] = field(default_factory=dict)
    v_tok: float = 0.0                  # last curve reserves (human units)
    v_quote: float = 0.0
    complete: bool = False
    at: float | None = None             # filled at (monotonic); None = pending
    wall: datetime | None = None
    tokens: float = 0.0
    market: float = 0.0                 # USD per token at our fill (spot, before our own impact)
    peak: float = 0.0
    trough: float = 0.0
    row: int | None = None
    closed: dict[str, Any] | None = None
    last_usd: float | None = None       # what selling all would have brought at the last good price (USD)
    last_mkt: float | None = None       # USD per token then
    priced_at: float | None = None      # monotonic time of that price (None: not priced since start)
    rejected: int = 0                   # curve reads in a row refused as a jump


class PairPaper:
    def __init__(self, settings: Settings | None = None) -> None:
        self.s = settings or get_settings()
        self.pending_new: list[dict[str, Any]] = []     # create messages waiting for the batched curve read
        self.held: dict[tuple[str, str], Held] = {}
        self.quote_usd: dict[str, tuple[float, float]] = {}    # mint -> (usd, monotonic time)
        self.quote_info: dict[str, dict[str, Any]] = {}       # mint -> {symbol, name, mint (parsed), at}
        self.creators: dict[str, deque[float]] = {}
        self.stats: Counter[str] = Counter()
        self.opened: list[Held] = []
        self.closed: list[Held] = []
        self.http: httpx.AsyncClient | None = None

    # ---- config helpers -----------------------------------------------------------------------------------------
    def rpc_url(self) -> str:
        return self.s.pair_rpc_url or self.s.live_rpc_url or self.s.solana_rpc_url

    def kinds(self) -> set[str]:
        return {k.strip() for k in (self.s.pair_kinds or "").split(",") if k.strip()}

    # ---- pure decisions (tested without network) ----------------------------------------------------------------
    def screen(self, msg: dict[str, Any], curve: dict[str, Any], coin: dict[str, Any] | None,
               quote: dict[str, Any] | None, quote_ata_frozen: bool, quote_symbol: str, quote_name: str,
               quote_usd: float | None, now: float) -> tuple[str | None, str]:
        """-> (strategy, why) to buy, or (None, reason skipped)."""
        if curve["quote_mint"] is None:
            return None, "sol pair"
        kind = classify_quote(quote_symbol, quote_name, curve["depth"])
        if (curve["quote_mint"] == USDC or kind == "stable") and self.s.pair_skip_usdc:
            return None, "stablecoin pair"
        strat = KIND_STRATEGY.get(kind)
        if strat is None or kind not in self.kinds():
            return None, f"kind {kind} off"
        if curve["complete"]:
            return None, "curve complete"
        if curve["mayhem"]:
            return None, "mayhem"
        if curve["depth"] > self.s.pair_max_depth:
            return None, "too deep"
        probs = coin_problems(coin) + quote_problems(quote)
        if quote_ata_frozen:
            probs.append("curve's quote account frozen")
        if probs:
            return None, "unsafe: " + ", ".join(probs)
        if not quote_usd or quote_usd <= 0:
            return None, "no quote price"
        sold_pct = max(REAL_TOKENS_START - curve["r_tok"] / 1e6, 0.0) / TOTAL_SUPPLY * 100
        if sold_pct > self.s.pair_max_launch_pct:
            return None, "launch bundle"
        host = (urlparse(str(msg.get("uri") or "")).hostname or "").lower()
        if host in BUNDLER_HOSTS:
            return None, "bundler host"
        launches = self.creators.setdefault(curve["creator"], deque())
        while launches and now - launches[0] > 86400:
            launches.popleft()
        launches.append(now)
        if len(launches) > self.s.pair_max_creator_launches:
            return None, "serial creator"
        if sum(1 for h in self.held.values() if h.closed is None) >= self.s.pair_max_open:
            return None, "max open"
        if (strat, str(msg.get("mint"))) in self.held:
            return None, "already held"
        return strat, f"paired with {quote_symbol or curve['quote_mint'][:6]} ({kind}), {sold_pct:.1f}% bought at launch"

    def fee_pct(self, curve: dict[str, Any], quote: dict[str, Any] | None) -> float:
        creator = curve["creator_fee_bps"] / 100 if curve["creator_fee_bps"] else self.s.pair_creator_fee_pct
        qtf = ((quote or {}).get("ext") or {}).get("transfer_fee_bps", 0) / 100
        return self.s.pair_protocol_fee_pct + creator + qtf

    def market_usd(self, h: Held) -> float | None:
        q = self.quote_usd.get(h.quote)
        if not q or not h.v_tok:
            return None
        return h.v_quote / h.v_tok * q[0]

    def on_curve(self, h: Held, curve: dict[str, Any], now: float) -> None:
        """A fresh read of the coin's curve: fill a pending buy, or check the exits."""
        v_tok, v_q = curve["v_tok"] / 1e6, curve["v_quote"] / 10 ** h.qdec
        if v_tok <= 0 or v_q <= 0:        # emptied curve (migrated): graduated, at the last price we had
            h.complete = h.complete or curve["complete"] or h.at is not None
            self.step(h, now)
            return
        if h.v_tok and h.v_quote and not h.v_quote / h.v_tok / 50 <= v_q / v_tok <= h.v_quote / h.v_tok * 50:
            # a 50x jump between two polls is usually a bad read, not a trade; three reads in a row that agree are
            # real (2026-12-15: a coin that crashed while the RPC was down was refused forever and never sold)
            h.rejected += 1
            if h.rejected < 3:
                self.step(h, now)         # time exits still apply
                return
        h.rejected = 0
        h.v_tok, h.v_quote, h.complete = v_tok, v_q, curve["complete"]
        self.step(h, now)

    def step(self, h: Held, now: float) -> None:
        if h.closed is not None:
            return
        mkt = self.market_usd(h)
        if mkt is None:
            # no price (quote price or curve unreadable). The max hold still ends the trade, at the last good
            # price (2026-12-15: 17 of 110 trades ran past 2 h, up to ~21 h, waiting for a price)
            if h.at is None:
                if now > h.decided + self.s.pair_latency_s + 60:
                    h.closed = {"reason": "skip_no_price"}
            elif now - h.at >= self.s.pair_max_hold_s:
                self._close(h, "time_no_price" if h.last_usd is None else "time",
                            h.last_usd if h.last_usd is not None else self.s.pair_size_usd,
                            h.last_mkt if h.last_mkt is not None else h.market)
            return
        cost = self.s.pair_swap_cost_pct / 100
        qusd = self.quote_usd[h.quote][0]
        if h.at is None:
            if now < h.decided + self.s.pair_latency_s:
                return
            if h.complete:
                h.closed = {"reason": "skip_complete"}
                return
            from app import paper_switches

            if paper_switches.paused(h.strategy):
                h.closed = {"reason": "skip_paused"}
                return
            quote_in = self.s.pair_size_usd * (1 - cost) / qusd * (1 - h.fee_pct / 100)
            h.tokens = buy_tokens(h.v_tok, h.v_quote, quote_in)
            if h.tokens <= 0:
                return
            h.v_tok, h.v_quote = h.v_tok - h.tokens, h.v_quote + quote_in   # our own buy moves the curve
            h.at, h.wall, h.market = now, _now(), mkt
            h.why = f"{h.why}, +{now - h.decided:.0f}s"
            h.last_usd, h.last_mkt, h.priced_at = self.sell_value(h), mkt, now
            self.opened.append(h)
            return
        h.last_usd, h.last_mkt, h.priced_at = self.sell_value(h), mkt, now
        pct = (mkt / h.market - 1) * 100 if h.market else 0.0
        h.peak, h.trough = max(h.peak, pct), min(h.trough, pct)
        reason = None
        if h.complete:
            reason = "graduated"
        elif self.s.pair_tp_pct and pct >= self.s.pair_tp_pct:
            reason = "take_profit"
        elif self.s.pair_sl_pct and pct <= self.s.pair_sl_pct:
            reason = "stop_loss"
        elif now - h.at >= self.s.pair_max_hold_s:
            reason = "time"
        if reason:
            usd = h.last_usd or 0.0
            if reason == "graduated":
                usd *= 1 - self.s.pair_grad_exit_extra_pct / 100
            self._close(h, reason, usd, mkt)

    def _close(self, h: Held, reason: str, usd: float, mkt: float) -> None:
        pnl = usd - self.s.pair_size_usd
        h.closed = {"reason": reason, "exit": mkt, "pnl": pnl, "pnl_pct": pnl / self.s.pair_size_usd * 100,
                    "exit_wall": _now()}
        self.closed.append(h)

    def sell_value(self, h: Held) -> float:
        """USD we would get selling all our tokens now: curve -> quote (fee) -> USD (swap cost)."""
        q = self.quote_usd.get(h.quote)
        if not q:
            return 0.0
        out = sell_quote(h.v_tok, h.v_quote, h.tokens) * (1 - h.fee_pct / 100)
        return out * q[0] * (1 - self.s.pair_swap_cost_pct / 100)

    # ---- network ----------------------------------------------------------------------------------------------------
    async def _rpc(self, method: str, params: list[Any]) -> Any:
        """One JSON-RPC call; a rate limit (429) is waited out and retried twice (0.5 s, then 1.5 s)."""
        assert self.http is not None
        for wait in (0.5, 1.5, None):
            r = await self.http.post(self.rpc_url(), json={"jsonrpc": "2.0", "id": 1, "method": method,
                                                           "params": params})
            if r.status_code != 429 or wait is None:
                break
            self.stats["rpc_429"] += 1
            await asyncio.sleep(wait)
        r.raise_for_status()
        body = r.json()
        if "error" in body:
            raise RuntimeError(str(body["error"])[:200])
        return body["result"]

    async def accounts(self, keys: list[str]) -> dict[str, tuple[bytes, str] | None]:
        """getMultipleAccounts in chunks of 100 -> {key: (data, owner) or None}."""
        out: dict[str, tuple[bytes, str] | None] = {}
        for i in range(0, len(keys), 100):
            chunk = keys[i:i + 100]
            res = await self._rpc("getMultipleAccounts", [chunk, {"encoding": "base64", "commitment": "processed"}])
            for k, v in zip(chunk, res.get("value") or []):
                out[k] = (base64.b64decode(v["data"][0]), v["owner"]) if v else None
        return out

    async def refresh_quote_prices(self, mints: set[str], max_age: float = 20.0) -> None:
        now = time.monotonic()
        need = [m for m in mints if now - self.quote_usd.get(m, (0, -1e9))[1] > max_age]
        for i in range(0, len(need), 50):
            try:
                assert self.http is not None
                r = await self.http.get(f"{self.s.jupiter_api_url}/price/v3", params={"ids": ",".join(need[i:i + 50])})
                for m, v in (r.json() or {}).items():
                    if isinstance(v, dict) and v.get("usdPrice"):
                        self.quote_usd[m] = (float(v["usdPrice"]), now)
            except Exception as exc:
                log.warning("pair paper: quote prices unavailable (%s)", exc)

    async def quote_meta(self, mint: str) -> tuple[str, str]:
        """Symbol and name: from the mint's own Token-2022 metadata when it has it, else Jupiter's token search
        (a failed lookup is tried again after 5 minutes, not kept empty)."""
        info = self.quote_info.setdefault(mint, {})
        parsed = info.get("mint") or {}
        if not info.get("symbol") and parsed.get("symbol"):
            info["symbol"], info["name"] = parsed["symbol"], parsed.get("name", "")
        if not info.get("symbol") and time.monotonic() - info.get("meta_tried", -1e9) > 300:
            info["meta_tried"] = time.monotonic()
            info["symbol"], info["name"] = "", ""
            try:
                assert self.http is not None
                r = await self.http.get(f"{self.s.jupiter_api_url}/tokens/v2/search", params={"query": mint})
                for t in r.json() or []:
                    if t.get("id") == mint:
                        info["symbol"], info["name"] = str(t.get("symbol") or "")[:20], str(t.get("name") or "")[:60]
                        break
            except Exception as exc:
                log.warning("pair paper: no token info for %s (%s)", mint, exc)
        return info.get("symbol", ""), info.get("name", "")

    async def check_new(self) -> None:
        """Read the curves of the coins created in the last second; screen the ones on a custom pair."""
        batch, self.pending_new = self.pending_new, []
        if not batch:
            return
        now = time.monotonic()
        try:
            curves = await self.accounts([m["bondingCurveKey"] for m in batch])
        except Exception as exc:
            log.warning("pair paper: curve read failed (%s)", exc)
            self.stats["rpc_error"] += 1
            for m in batch:                    # try the batch again next second (3 times)
                m["_tries"] = m.get("_tries", 0) + 1
            self.pending_new = [m for m in batch if m["_tries"] <= 3] + self.pending_new
            return
        found: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for m in batch:
            acc = curves.get(m["bondingCurveKey"])
            if acc is None:                    # not visible yet at our RPC: try again next second (3 times)
                m["_tries"] = m.get("_tries", 0) + 1
                if m["_tries"] <= 3:
                    self.pending_new.append(m)
                else:
                    self.stats["curve_missing"] += 1
                continue
            c = parse_curve(acc[0])
            if c is None:
                continue
            self.stats["seen"] += 1
            if c["quote_mint"] is None:
                self.stats["sol_pair"] += 1
                continue
            self.stats["custom_pair"] += 1
            found.append((m, c))
        if not found:
            return
        # mints, quote mints (cached 10 min: a pause shows up) and the curves' quote accounts
        stale = {c["quote_mint"] for _, c in found
                 if now - self.quote_info.get(c["quote_mint"], {}).get("at", -1e9) > 600}
        try:
            got = await self.accounts([m["mint"] for m, _ in found] + sorted(stale))
            for q in stale:
                acc = got.get(q)
                self.quote_info.setdefault(q, {}).update(
                    mint=parse_mint(*acc) if acc else None, at=now)
            atas = {}
            for m, c in found:
                qm = self.quote_info[c["quote_mint"]].get("mint")
                if qm:
                    atas[m["mint"]] = associated_token_address(m["bondingCurveKey"], c["quote_mint"], qm["program"])
            ata_acc = await self.accounts(list(atas.values())) if atas else {}
        except Exception as exc:
            log.warning("pair paper: mint read failed (%s)", exc)
            self.stats["rpc_error"] += 1
            return
        await self.refresh_quote_prices({c["quote_mint"] for _, c in found})
        for m, c in found:
            coin_acc = got.get(m["mint"])
            coin = parse_mint(*coin_acc) if coin_acc else None
            qinfo = self.quote_info[c["quote_mint"]]
            quote = qinfo.get("mint")
            sym, name = await self.quote_meta(c["quote_mint"])
            ata = ata_acc.get(atas.get(m["mint"], ""))
            qusd = self.quote_usd.get(c["quote_mint"], (None, 0))[0]
            strat, why = self.screen(m, c, coin, quote, token_account_frozen(ata[0] if ata else None), sym, name,
                                     qusd, now)
            if strat is None:
                self.stats["skip " + why.split(":")[0]] += 1
                log.info("pair paper: skip %s %s paired with %s: %s", m.get("symbol"), m["mint"], sym or c["quote_mint"], why)
                continue
            self.stats["decided"] += 1
            h = Held(strategy=strat, mint=m["mint"], symbol=str(m.get("symbol") or "")[:60],
                     curve=m["bondingCurveKey"], quote=c["quote_mint"], quote_symbol=sym, kind=strat[5:],
                     qdec=quote["decimals"], fee_pct=self.fee_pct(c, quote), decided=now, why=why,
                     features={"curve": m["bondingCurveKey"], "quote_mint": c["quote_mint"], "quote_symbol": sym,
                               "quote_name": name, "depth": c["depth"], "creator": c["creator"],
                               "quote_freeze_authority": bool(quote["freeze_authority"]),
                               "quote_permanent_delegate": bool(quote["ext"].get("permanent_delegate")),
                               "launch_pct": round(max(REAL_TOKENS_START - c["r_tok"] / 1e6, 0) / TOTAL_SUPPLY * 100, 2)})
            h.v_tok, h.v_quote = c["v_tok"] / 1e6, c["v_quote"] / 10 ** h.qdec
            self.held[(strat, h.mint)] = h

    async def poll(self) -> None:
        """Re-read the curves of everything pending or held; fill / exit."""
        live = [h for h in self.held.values() if h.closed is None]
        if not live:
            return
        await self.refresh_quote_prices({h.quote for h in live})
        try:
            got = await self.accounts(sorted({h.curve for h in live}))
        except Exception as exc:
            log.warning("pair paper: price poll failed (%s)", exc)
            got = {}                      # no prices this round: the time exits still run below
        now = time.monotonic()
        for h in live:
            acc = got.get(h.curve)
            c = parse_curve(acc[0]) if acc else None
            if c is None:
                self.step(h, now)          # time exits still apply
                continue
            self.on_curve(h, c, now)

    # ---- persistence -----------------------------------------------------------------------------------------------
    async def flush(self, session) -> None:
        from app import paper_switches

        await paper_switches.refresh(session)
        s = self.s
        for h in self.opened:
            row = PaperPosition(strategy=h.strategy, chain=Chain.solana, token_address=h.mint, symbol=h.symbol,
                                trigger=h.why[:160], status="open", size_usd=s.pair_size_usd, entry_time=h.wall,
                                entry_price=h.market, fill_price=s.pair_size_usd / h.tokens, tp_pct=s.pair_tp_pct,
                                sl_pct=s.pair_sl_pct, max_hold_minutes=max(int(s.pair_max_hold_s // 60), 1),
                                remaining_frac=1.0, proceeds_usd=0.0,
                                features={**h.features, "curve": h.curve, "quote_mint": h.quote,
                                          "quote_symbol": h.quote_symbol, "tokens": h.tokens, "qdec": h.qdec,
                                          "fee_pct": h.fee_pct,
                                          "quote_usd": (self.quote_usd.get(h.quote) or (None,))[0]})
            session.add(row)
            await session.flush()
            h.row = row.id
            await self._tell(f"🧪 Paper شراء {h.strategy}: {h.symbol} ${s.pair_size_usd:g}\n{h.why}\n"
                             f"https://pump.fun/coin/{h.mint}")
        self.opened.clear()
        for h in self.closed:
            row = await session.get(PaperPosition, h.row) if h.row else None
            if row is not None:
                c = h.closed or {}
                row.status, row.exit_time, row.exit_reason = "closed", c["exit_wall"], c["reason"]
                row.exit_price = row.last_price = c["exit"]
                row.peak_pct, row.trough_pct = h.peak, h.trough
                row.pnl_usd, row.pnl_pct = c["pnl"], c["pnl_pct"]
                row.proceeds_usd, row.remaining_frac = c["pnl"] + row.size_usd, 0.0
                await self._tell(f"🧪 Paper بيع {h.strategy}: {h.symbol} ({c['reason']}) "
                                 f"{c['pnl']:+.2f}$ ({c['pnl_pct']:+.0f}%)")
        self.closed = [h for h in self.closed if h.row is None]
        stamp = _now()
        for key, h in list(self.held.items()):
            if h.closed is not None and h not in self.closed:
                del self.held[key]
                continue
            if h.at is None or h.row is None:
                continue
            row = await session.get(PaperPosition, h.row)
            mkt = self.market_usd(h)
            if row is None or mkt is None:
                continue
            pnl = self.sell_value(h) - s.pair_size_usd
            row.features = {**(row.features or {}), "quote_usd": self.quote_usd[h.quote][0]}   # for a restart
            row.last_price, row.last_priced_at = mkt, stamp
            row.peak_pct, row.trough_pct = h.peak, h.trough
            row.pnl_usd, row.pnl_pct = pnl, pnl / s.pair_size_usd * 100
        await session.commit()

    async def resume(self, session) -> None:
        """Open rows from before a restart: carry on managing them (curve and size are in `features`)."""
        rows = (await session.execute(select(PaperPosition).where(
            PaperPosition.strategy.in_(PAIR_STRATEGIES), PaperPosition.status == "open"))).scalars().all()
        for p in rows:
            f = p.features or {}
            if not f.get("curve") or not f.get("tokens"):
                p.status, p.exit_reason, p.exit_time = "closed", "restart", _now()
                p.exit_price = p.last_price or p.entry_price
                p.pnl_usd, p.pnl_pct = p.pnl_usd or 0.0, p.pnl_pct or 0.0
                continue
            age = (_now() - p.entry_time.replace(tzinfo=p.entry_time.tzinfo or timezone.utc)).total_seconds()
            h = Held(strategy=p.strategy, mint=p.token_address, symbol=p.symbol, curve=f["curve"],
                     quote=f["quote_mint"], quote_symbol=f.get("quote_symbol", ""), kind=p.strategy[5:],
                     qdec=int(f["qdec"]), fee_pct=float(f["fee_pct"]), decided=time.monotonic() - age,
                     why=p.trigger, features=f, at=time.monotonic() - age, wall=p.entry_time,
                     tokens=float(f["tokens"]), market=p.entry_price, peak=p.peak_pct or 0.0,
                     trough=p.trough_pct or 0.0, row=p.id,
                     last_usd=p.pnl_usd + p.size_usd if p.pnl_usd is not None else None,
                     last_mkt=p.last_price or p.entry_price)
            if f.get("quote_usd") and h.quote not in self.quote_usd:
                # the last quote price we had, marked old so it is refreshed (but still used if Jupiter has none)
                self.quote_usd[h.quote] = (float(f["quote_usd"]), -1e9)
            self.held[(p.strategy, p.token_address)] = h
        await session.commit()
        if rows:
            log.info("pair paper: resumed %d open trades", len(self.held))

    async def _tell(self, text: str) -> None:
        if not (self.s.pair_telegram and self.s.telegram_bot_token and self.s.telegram_chat_id and self.http):
            return
        try:
            await self.http.post(f"https://api.telegram.org/bot{self.s.telegram_bot_token}/sendMessage",
                                 json={"chat_id": self.s.telegram_chat_id, "text": text,
                                       "disable_web_page_preview": True})
        except Exception:
            log.warning("pair paper: telegram failed", exc_info=True)

    # ---- loop ---------------------------------------------------------------------------------------------------------
    async def run_forever(self) -> None:
        if not self.s.pair_paper_enabled:
            return
        import websockets

        from app.db import SessionLocal

        self.http = httpx.AsyncClient(timeout=15)
        async with SessionLocal() as session:
            await self.resume(session)
        log.info("pair paper: started (RPC %s)", urlparse(self.rpc_url()).hostname)
        backoff = 2.0
        # one price loop for the life of the bot, apart from the feed: started per connection, every feed drop left
        # another one running, and 20 of them polled the RPC into refusing nearly every read (2026-12-16)
        loop = asyncio.create_task(self._keep_loop(SessionLocal))
        try:
            while True:
                try:
                    async with websockets.connect(FEED_URL, ping_interval=20, max_size=2 ** 20) as pp:
                        await pp.send(json.dumps({"method": "subscribeNewToken"}))
                        log.info("pair paper: connected to PumpPortal new tokens")
                        backoff = 2.0
                        await self._read(pp)
                    raise ConnectionError("feed closed")     # a clean close: reconnect with the same wait
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("pair paper: feed error %s; reconnecting in %.0fs", exc, backoff)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60.0)
        finally:
            loop.cancel()

    async def _keep_loop(self, SessionLocal) -> None:
        while True:
            try:
                await self._loop(SessionLocal)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("pair paper: price loop failed; starting it again")
                await asyncio.sleep(2.0)

    async def _read(self, pp) -> None:
        async for raw in pp:
            msg = json.loads(raw)
            if isinstance(msg, dict) and msg.get("txType") == "create" and msg.get("mint") and msg.get("bondingCurveKey"):
                if len(self.pending_new) < 2000:
                    self.pending_new.append(msg)

    async def _loop(self, SessionLocal) -> None:
        last_poll = last_flush = last_stats = time.monotonic()
        while True:
            await asyncio.sleep(1.0)
            await self.check_new()
            now = time.monotonic()
            if now - last_poll >= self.s.pair_poll_s:
                last_poll = now
                await self.poll()
            if now - last_flush >= 5.0 and (self.opened or self.closed or self.held):
                last_flush = now
                async with SessionLocal() as session:
                    await self.flush(session)
            if now - last_stats >= 3600:
                last_stats = now
                log.info("pair paper: last hour %s", dict(self.stats))
                self.stats.clear()
