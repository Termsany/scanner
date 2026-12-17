"""Paper trades of $5 in new pump.fun coins, two ways side by side (user's request 2026-12-15). Simulated only: no
keys, no transactions, no money.

Question it answers: if we put COIN5_SIZE_USD into new pump.fun coins, took the capital back at +100 % and let the
rest ride to 70 % of the bonding curve, would it make money after fees? And does a filter at entry do better than
buying every coin?

Strategies (results on /paper):
  coin5_all       every new SOL-paired coin (every COIN5_SAMPLE_EVERY-th), bought COIN5_LATENCY_S after its create
  coin5_filtered  a new coin that reaches COIN5_ENTRY_MIN_PCT..COIN5_ENTRY_MAX_PCT of its curve within
                  COIN5_WATCH_S of launch, and then passes all of:
                    sell check   no mint / freeze authority, no Token-2022 extension that can block or tax a sell
                                 (app/pair_curve.coin_problems), not a mayhem coin
                    no bundle    at most COIN5_MAX_LAUNCH_PCT of the supply bought at our first read (dev buy +
                                 bundle), and snipers (first buy within ~1 s of the create) holding at most
                                 COIN5_MAX_SNIPER_PCT now
                    buyers       at least COIN5_MIN_HOLDERS real holders (the curve itself not counted)
                    dev          the creator holds at most COIN5_MAX_DEV_PCT, and no one holds more than COIN5_MAX_TOP1_PCT
                    creator      not more than COIN5_MAX_CREATOR_LAUNCHES coins from the same creator in 24 h; metadata
                                 not on a known bundler host
                  Holders come from the coin's own history (app/curve_holders.py, Helius); when that read fails,
                  from getTokenLargestAccounts (top 20 accounts; snipers then unknown and not checked).

  coin5_fresh     the creator's first coin we know of in COIN5_FRESH_CREATOR_WINDOW_S (user's request 2026-12-15:
                  on 281 coin5_all trades, first coins with 15+ buyers held all 7 of the +100 % winners), bought as
                  soon as COIN5_FRESH_MIN_BUYERS wallets other than the creator hold it: counted at coin5_all's entry
                  time (COIN5_LATENCY_S) and again every poll until COIN5_FRESH_WINDOW_S after the create.
                  Buyers from getTokenLargestAccounts (top 20). Creators: every coin seen since the start, plus
                  coin5_all's rows of the window at a restart; until then (COIN5_FRESH_WARMUP_S) nothing is bought.

Exits, all strategies (no stop loss: the user's choice):
  capital back   at +COIN5_TP_PCT on the market price, sell just enough to get COIN5_SIZE_USD back (about half)
  the rest       sold when the curve reaches COIN5_EXIT_PROGRESS_PCT (70 %), at graduation, or after COIN5_MAX_HOLD_S
                 (no sale when it falls back to the entry price: the user's choice 2026-12-15)
  no move        if the capital-back sale has not happened within COIN5_IDLE_S, everything is sold

Fill: the curve's reserves at the moment (constant-product math, so our own price impact is in), the pump fee
(COIN5_FEE_PCT) and COIN5_SLIPPAGE_PCT each way, and COIN5_TX_COST_USD for every transaction (priority + base fee:
on $5 it matters). Prices: every watched or held curve is read over RPC (getMultipleAccounts, 100 per call) every
COIN5_POLL_S; SOL/USD from Jupiter. Feed: PumpPortal's free `subscribeNewToken`. Off unless COIN5_PAPER_ENABLED.
Open trades survive a restart (curve, tokens and proceeds kept in `features`).
"""

from __future__ import annotations

import asyncio
import json
import logging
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
from app.pair_curve import BUNDLER_HOSTS, REAL_TOKENS_START, TOTAL_SUPPLY, coin_problems, parse_curve, parse_mint

log = logging.getLogger("coin5")

FEED_URL = "wss://pumpportal.fun/api/data"
ALL, FILTERED, FRESH = "coin5_all", "coin5_filtered", "coin5_fresh"
COIN5_STRATEGIES = (ALL, FILTERED, FRESH)
SOL_MINT = "So11111111111111111111111111111111111111112"
CURVE_K = 30.0 * 1_073_000_000      # SOL x tokens of a classic curve


def _now() -> datetime:
    return datetime.now(timezone.utc)


def progress_pct(r_tok_raw: float) -> float:
    """How far along the bonding curve: share of the 793.1M sellable tokens already bought."""
    return max(0.0, min(100.0, (REAL_TOKENS_START - r_tok_raw / 1e6) / REAL_TOKENS_START * 100))


@dataclass
class Coin:
    """A new coin we watch (curve read every poll)."""
    mint: str
    symbol: str
    curve: str
    created: float                     # monotonic
    creator: str = ""
    uri: str = ""
    v_tok: float = 0.0                 # tokens (human), SOL (human)
    v_sol: float = 0.0
    progress: float = 0.0
    complete: bool = False
    read: bool = False                 # at least one curve read
    launch_pct: float | None = None    # supply bought at our first read
    sol_pair: bool = True
    all_due: float | None = None       # coin5_all: fill at (monotonic)
    filt_state: str = "watch"          # watch -> checking -> due -> done
    filt_due: float = 0.0
    filt_why: str = ""
    filt_feat: dict[str, Any] = field(default_factory=dict)
    fresh_due: float | None = None     # coin5_fresh: next buyer count at (monotonic); None = not / no longer
    fresh_until: float = 0.0
    fresh_checking: bool = False


@dataclass
class Pos:
    """A $5 paper position."""
    strategy: str
    mint: str
    symbol: str
    curve: str
    why: str
    at: float                          # monotonic fill time
    wall: datetime
    market: float                      # USD per token at our fill (before our own impact)
    tokens0: float
    tokens: float                      # still held
    features: dict[str, Any] = field(default_factory=dict)
    v_tok: float = 0.0
    v_sol: float = 0.0
    progress: float = 0.0
    complete: bool = False
    proceeds: float = 0.0              # USD from sales so far
    capital_back: bool = False
    peak: float = 0.0
    trough: float = 0.0
    row: int | None = None
    closed: dict[str, Any] | None = None
    dirty: bool = False                # a partial sale not written yet


class Coin5Paper:
    def __init__(self, settings: Settings | None = None, sol_usd: float = 0.0) -> None:
        self.s = settings or get_settings()
        self.sol_usd = sol_usd
        self.coins: dict[str, Coin] = {}
        self.pos: dict[tuple[str, str], Pos] = {}
        self.creators: dict[str, deque[float]] = {}
        self.launches: dict[str, deque[float]] = {}    # creator -> create times (monotonic), every coin seen
        self.started = time.monotonic()
        self.seeded = False                             # creators loaded from coin5_all rows at start
        self.stats: Counter[str] = Counter()
        self.opened: list[Pos] = []
        self.closed: list[Pos] = []
        self.seen = 0
        self.http: httpx.AsyncClient | None = None
        self._checks: set[asyncio.Task] = set()

    def rpc_url(self) -> str:
        return self.s.coin5_rpc_url or self.s.pair_rpc_url or self.s.live_rpc_url or self.s.solana_rpc_url

    def holders_url(self) -> str:
        return self.s.coin5_holders_rpc_url or self.s.live_rpc_url or self.s.solana_rpc_url

    # ---- money math (pure) ----------------------------------------------------------------------------------------
    def _cut(self) -> float:
        return (1 - self.s.coin5_fee_pct / 100) * (1 - self.s.coin5_slippage_pct / 100)

    def buy(self, v_tok: float, v_sol: float) -> tuple[float, float]:
        """-> (tokens, SOL in) for COIN5_SIZE_USD at these reserves."""
        usd = self.s.coin5_size_usd - self.s.coin5_tx_cost_usd
        if usd <= 0 or not self.sol_usd:
            return 0.0, 0.0
        sol_in = usd / self.sol_usd * self._cut()
        return v_tok * sol_in / (v_sol + sol_in), sol_in

    def sell_usd(self, v_tok: float, v_sol: float, tokens: float) -> float:
        """USD from selling `tokens` now, after the fee, slippage and the transaction cost."""
        if tokens <= 0 or not self.sol_usd:
            return 0.0
        sol = v_sol * tokens / (v_tok + tokens) * self._cut()
        return sol * self.sol_usd - self.s.coin5_tx_cost_usd

    def tokens_for(self, v_tok: float, v_sol: float, usd: float, have: float) -> float:
        """Fewest tokens whose sale brings `usd` (all of them if even that is not enough)."""
        if self.sell_usd(v_tok, v_sol, have) <= usd:
            return have
        lo, hi = 0.0, have
        for _ in range(50):
            mid = (lo + hi) / 2
            if self.sell_usd(v_tok, v_sol, mid) >= usd:
                hi = mid
            else:
                lo = mid
        return hi

    def market(self, v_tok: float, v_sol: float) -> float | None:
        return v_sol / v_tok * self.sol_usd if v_tok and self.sol_usd else None

    # ---- new coins -------------------------------------------------------------------------------------------------
    def on_create(self, msg: dict[str, Any], now: float) -> None:
        mint, curve = msg.get("mint"), msg.get("bondingCurveKey")
        if not mint or not curve or mint in self.coins:
            return
        self.seen += 1
        self.stats["seen"] += 1
        if msg.get("is_mayhem_mode"):
            self.stats["skip mayhem"] += 1
            return
        if len(self.coins) >= self.s.coin5_max_watch:
            self.stats["skip watch full"] += 1
            return
        c = Coin(mint=str(mint), symbol=str(msg.get("symbol") or "")[:60], curve=str(curve), created=now,
                 creator=str(msg.get("traderPublicKey") or ""), uri=str(msg.get("uri") or ""))
        if self.s.coin5_all_enabled and self.seen % max(self.s.coin5_sample_every, 1) == 0:
            c.all_due = now + self.s.coin5_latency_s
        if not self.s.coin5_filtered_enabled:
            c.filt_state = "done"
        if self.first_coin(c.creator, now) and self.s.coin5_fresh_enabled:
            c.fresh_due, c.fresh_until = now + self.s.coin5_latency_s, now + self.s.coin5_fresh_window_s
        self.coins[c.mint] = c

    def first_coin(self, creator: str, now: float) -> bool:
        """Records this launch; True when it is the creator's first coin we know of in COIN5_FRESH_CREATOR_WINDOW_S
        (only once we know enough history: seeded from coin5_all rows, or running COIN5_FRESH_WARMUP_S)."""
        if not creator:
            return False
        seen = self.launches.setdefault(creator, deque())
        while seen and now - seen[0] > self.s.coin5_fresh_creator_window_s:
            seen.popleft()
        first = not seen
        seen.append(now)
        if len(self.launches) > 300_000:                # forget creators with nothing in the window
            for k in [k for k, v in self.launches.items() if not v or now - v[-1] > self.s.coin5_fresh_creator_window_s]:
                del self.launches[k]
        warm = self.seeded or now - self.started >= self.s.coin5_fresh_warmup_s
        if first and not warm:
            self.stats["fresh: warming up"] += 1
        return first and warm

    def on_curve(self, c: Coin, curve: dict[str, Any], now: float) -> None:
        """A fresh read of a watched coin's curve."""
        if curve["quote_mint"] is not None:          # a custom pair (stock / BTC / pump coin): app/pair_curve.py
            c.sol_pair = False
            c.all_due, c.filt_state, c.fresh_due = None, "done", None
            self.stats["skip custom pair"] += 1
            return
        v_tok, v_sol = curve["v_tok"] / 1e6, curve["v_quote"] / 1e9
        if not v_tok or (c.v_tok and not c.v_sol / c.v_tok / 50 <= v_sol / v_tok <= c.v_sol / c.v_tok * 50):
            return                                    # a 50x jump between two reads is a bad read
        c.v_tok, c.v_sol, c.complete = v_tok, v_sol, curve["complete"]
        c.progress = progress_pct(curve["r_tok"])
        if not c.read:
            c.read = True
            c.launch_pct = max(REAL_TOKENS_START - curve["r_tok"] / 1e6, 0.0) / TOTAL_SUPPLY * 100
            if curve["mayhem"]:
                c.filt_state, c.all_due, c.fresh_due = "done", None, None
                self.stats["skip mayhem"] += 1
        self.step_coin(c, now)

    def step_coin(self, c: Coin, now: float) -> None:
        if c.all_due is not None and now >= c.all_due and c.read:
            c.all_due = None
            lag = now - c.created
            self.open(ALL, c, now, f"new coin, +{lag:.0f}s, {c.progress:.1f}% of curve, "
                                   f"{c.launch_pct or 0:.1f}% bought at launch", {"launch_pct": c.launch_pct})
        if c.filt_state == "watch" and c.read:
            if c.complete or now - c.created > self.s.coin5_watch_s:
                c.filt_state = "done"
            elif c.progress > self.s.coin5_entry_max_pct:
                c.filt_state = "done"
                self.stats["filtered: jumped past entry"] += 1
            elif c.progress >= self.s.coin5_entry_min_pct:
                why = self.screen(c, now)
                if why:
                    c.filt_state = "done"
                    self.stats["filtered: " + why] += 1
                else:
                    c.filt_state = "checking"
                    self._start_check(c)
        if c.fresh_due is not None and now >= c.fresh_due and c.read and not c.fresh_checking:
            c.fresh_checking = True
            self._start_fresh(c)
        if c.filt_state == "due" and now >= c.filt_due:
            c.filt_state = "done"
            self.open(FILTERED, c, now, f"{c.filt_why}, at {c.progress:.1f}% (+{now - c.created:.0f}s)",
                      {**c.filt_feat, "launch_pct": c.launch_pct})

    def screen(self, c: Coin, now: float) -> str | None:
        """The checks that need no extra read. -> reason to skip, or None."""
        if (c.launch_pct or 0) > self.s.coin5_max_launch_pct:
            return "bundle at launch"
        host = (urlparse(c.uri).hostname or "").lower()
        if host in BUNDLER_HOSTS:
            return "bundler host"
        if c.creator:
            launches = self.creators.setdefault(c.creator, deque())
            while launches and now - launches[0] > 86400:
                launches.popleft()
            launches.append(now)
            if len(launches) > self.s.coin5_max_creator_launches:
                return "serial creator"
        return None

    def judge(self, mint_acc: tuple[bytes, str] | None, h: dict[str, Any] | None) -> str | None:
        """Sell check + holders. -> reason to skip, or None."""
        probs = coin_problems(parse_mint(*mint_acc) if mint_acc else None)
        if probs:
            return "unsafe: " + ", ".join(probs)
        if h is None:
            return "holders unknown"
        s = self.s
        if h["holders"] < s.coin5_min_holders:
            return "few holders"
        if h.get("dev_hold_pct") is not None and h["dev_hold_pct"] > s.coin5_max_dev_pct:
            return "dev holds a lot"
        if h["top1_pct"] > s.coin5_max_top1_pct:
            return "one big holder"
        if h.get("sniper_hold_pct") is not None and h["sniper_hold_pct"] > s.coin5_max_sniper_pct:
            return "snipers holding"
        return None

    # ---- positions -------------------------------------------------------------------------------------------------
    def open(self, strat: str, c: Coin, now: float, why: str, feat: dict[str, Any]) -> None:
        from app import paper_switches

        if c.complete or not c.sol_pair or not c.v_tok:
            return
        if paper_switches.paused(strat):
            return
        if sum(1 for p in self.pos.values() if p.closed is None) >= self.s.coin5_max_open:
            self.stats["skip max open"] += 1
            return
        mkt = self.market(c.v_tok, c.v_sol)
        tokens, sol_in = self.buy(c.v_tok, c.v_sol)
        if mkt is None or tokens <= 0:
            return
        p = Pos(strategy=strat, mint=c.mint, symbol=c.symbol, curve=c.curve, why=why, at=now, wall=_now(),
                market=mkt, tokens0=tokens, tokens=tokens, v_tok=c.v_tok - tokens, v_sol=c.v_sol + sol_in,
                progress=c.progress, features={**{k: v for k, v in feat.items() if v is not None},
                                               "entry_progress": round(c.progress, 2), "creator": c.creator})
        self.pos[(strat, c.mint)] = p
        self.opened.append(p)
        self.stats[f"opened {strat}"] += 1

    def on_pos_curve(self, p: Pos, curve: dict[str, Any], now: float) -> None:
        v_tok, v_sol = curve["v_tok"] / 1e6, curve["v_quote"] / 1e9
        # a position resumed after a restart may have no reserves yet: its first read is taken as it is
        if v_tok and (not p.v_tok or p.v_sol / p.v_tok / 50 <= v_sol / v_tok <= p.v_sol / p.v_tok * 50):
            p.v_tok, p.v_sol = v_tok, v_sol
            p.progress = progress_pct(curve["r_tok"])
        p.complete = p.complete or curve["complete"]
        self.step_pos(p, now)

    def step_pos(self, p: Pos, now: float) -> None:
        mkt = self.market(p.v_tok, p.v_sol)
        if mkt is None or p.closed is not None:
            return
        s = self.s
        pct = (mkt / p.market - 1) * 100
        p.peak, p.trough = max(p.peak, pct), min(p.trough, pct)
        age = now - p.at
        reason = None
        if p.complete:
            reason = "graduated"
        elif p.progress >= s.coin5_exit_progress_pct:
            reason = f"curve_{s.coin5_exit_progress_pct:g}"
        elif not p.capital_back:
            if pct >= s.coin5_tp_pct:
                sell = self.tokens_for(p.v_tok, p.v_sol, s.coin5_size_usd, p.tokens)
                if sell >= p.tokens * 0.999:
                    reason = "take_profit"
                else:
                    usd = self.sell_usd(p.v_tok, p.v_sol, sell)
                    p.v_sol -= p.v_sol * sell / (p.v_tok + sell)      # our sale moves the curve
                    p.v_tok += sell
                    p.tokens -= sell
                    p.proceeds += usd
                    p.capital_back, p.dirty = True, True
                    p.features["capital_back_after_s"] = round(age)
                    p.features["capital_back_sold_pct"] = round((1 - p.tokens / p.tokens0) * 100, 1)
                    return
            elif age >= s.coin5_idle_s:
                reason = "time"
        elif age >= s.coin5_max_hold_s:
            reason = "time"
        if reason:
            usd = self.sell_usd(p.v_tok, p.v_sol, p.tokens)
            if reason == "graduated":
                usd *= 1 - s.coin5_grad_exit_extra_pct / 100
            p.proceeds += usd
            p.tokens = 0.0
            pnl = p.proceeds - s.coin5_size_usd
            p.closed = {"reason": reason, "exit": mkt, "pnl": pnl, "pnl_pct": pnl / s.coin5_size_usd * 100,
                        "exit_wall": _now()}
            self.closed.append(p)

    def open_value(self, p: Pos) -> float:
        return p.proceeds + self.sell_usd(p.v_tok, p.v_sol, p.tokens)

    # ---- network ---------------------------------------------------------------------------------------------------
    async def _rpc(self, method: str, params: list[Any], url: str | None = None) -> Any:
        assert self.http is not None
        for wait in (0.5, 1.5, None):
            r = await self.http.post(url or self.rpc_url(),
                                     json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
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
        import base64

        out: dict[str, tuple[bytes, str] | None] = {}
        for i in range(0, len(keys), 100):
            chunk = keys[i:i + 100]
            res = await self._rpc("getMultipleAccounts", [chunk, {"encoding": "base64", "commitment": "processed"}])
            for k, v in zip(chunk, res.get("value") or []):
                out[k] = (base64.b64decode(v["data"][0]), v["owner"]) if v else None
        return out

    def _start_check(self, c: Coin) -> None:
        t = asyncio.get_running_loop().create_task(self._check(c))
        self._checks.add(t)
        t.add_done_callback(self._checks.discard)

    async def _check(self, c: Coin) -> None:
        """coin5_filtered: the mint's sell check and who holds the coin, then a fill after the latency."""
        try:
            mint_acc = (await self.accounts([c.mint])).get(c.mint)
            h = await self.holders(c, mint_acc)
            why = self.judge(mint_acc, h)
        except Exception as exc:
            log.info("coin5: check of %s failed: %s", c.mint[:8], exc)
            why = "check failed"
            h = None
        if why:
            c.filt_state = "done"
            self.stats["filtered: " + why.split(":")[0]] += 1
            return
        assert h is not None
        c.filt_feat = {k: h.get(k) for k in ("holders", "dev_hold_pct", "top1_pct", "sniper_hold_pct", "src")}
        dev = "?" if h.get("dev_hold_pct") is None else f"{h['dev_hold_pct']:.1f}%"
        c.filt_why = (f"{h['holders']}{'+' if h.get('src') == 'top20' else ''} holders, dev {dev}, "
                      f"top {h['top1_pct']:.1f}%, launch {c.launch_pct or 0:.1f}%")
        c.filt_due = time.monotonic() + self.s.coin5_latency_s
        c.filt_state = "due"

    def _start_fresh(self, c: Coin) -> None:
        t = asyncio.get_running_loop().create_task(self._fresh(c))
        self._checks.add(t)
        t.add_done_callback(self._checks.discard)

    def fresh_result(self, c: Coin, buyers: int | None, now: float) -> None:
        """coin5_fresh: buy at COIN5_FRESH_MIN_BUYERS+ buyers, else count again next poll until the window ends."""
        c.fresh_checking = False
        if c.fresh_due is None:
            return
        if buyers is not None and buyers >= self.s.coin5_fresh_min_buyers:
            c.fresh_due = None
            self.open(FRESH, c, now, f"creator's first coin, {buyers}{'+' if buyers >= 19 else ''} buyers, "
                                     f"+{now - c.created:.0f}s, {c.progress:.1f}% of curve",
                      {"buyers": buyers, "launch_pct": c.launch_pct})
        elif now + self.s.coin5_poll_s <= c.fresh_until:
            c.fresh_due = now + self.s.coin5_poll_s
        else:
            c.fresh_due = None
            self.stats["fresh: few buyers"] += 1

    async def _fresh(self, c: Coin) -> None:
        buyers = None
        try:
            buyers = await self.buyers(c)
        except Exception as exc:
            self.stats["fresh: count failed"] += 1
            log.debug("coin5: buyers of %s unread (%s)", c.mint[:8], exc)
        self.fresh_result(c, buyers, time.monotonic())

    async def buyers(self, c: Coin) -> int:
        """Wallets holding the coin other than the curve and its creator, from getTokenLargestAccounts (top 20 accounts,
        so 19 means 19 or more)."""
        from app.solana_pda import TOKEN_2022_PROGRAM, TOKEN_PROGRAM, associated_token_address

        res = await self._rpc("getTokenLargestAccounts", [c.mint, {"commitment": "processed"}],
                              url=self.holders_url())    # the public RPC refuses this call
        rows = [r for r in res.get("value") or [] if float(r.get("uiAmount") or 0) > 0]
        skip = {associated_token_address(o, c.mint, prog) for o in (c.curve, c.creator) if o
                for prog in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM)}
        return sum(1 for r in rows if r["address"] not in skip)

    async def holders(self, c: Coin, mint_acc: tuple[bytes, str] | None) -> dict[str, Any] | None:
        from app import curve_holders

        try:
            got = await asyncio.wait_for(curve_holders.check(self.holders_url(), c.mint, self.http), 8.0)
            return {**got, "src": "history"}
        except Exception as exc:
            self.stats["holders: history failed"] += 1
            log.debug("coin5: history of %s unread (%s), using largest accounts", c.mint[:8], exc)
        if mint_acc is None:
            return None
        from app.solana_pda import associated_token_address

        prog = mint_acc[1]
        res = await self._rpc("getTokenLargestAccounts", [c.mint, {"commitment": "confirmed"}],
                              url=self.holders_url())    # the public RPC refuses this call
        rows = res.get("value") or []
        curve_ata = associated_token_address(c.curve, c.mint, prog)
        dev_ata = associated_token_address(c.creator, c.mint, prog) if c.creator else None
        held = [(r["address"], float(r.get("uiAmount") or 0)) for r in rows
                if r["address"] != curve_ata and float(r.get("uiAmount") or 0) > 0]
        top = max((a for _, a in held), default=0.0)
        dev = next((a for k, a in held if k == dev_ata), 0.0)
        return {"holders": len(held), "top1_pct": round(top / TOTAL_SUPPLY * 100, 2),
                "dev_hold_pct": round(dev / TOTAL_SUPPLY * 100, 2), "sniper_hold_pct": None, "src": "top20"}

    async def refresh_sol_usd(self) -> None:
        try:
            assert self.http is not None
            r = await self.http.get(f"{self.s.jupiter_api_url}/price/v3", params={"ids": SOL_MINT})
            self.sol_usd = float(r.json()[SOL_MINT]["usdPrice"])
        except Exception as exc:
            log.warning("coin5: SOL price unavailable (%s)", exc)

    async def poll(self) -> None:
        """Read every watched coin's and every held position's curve once."""
        now = time.monotonic()
        self.forget(now)
        live = [p for p in self.pos.values() if p.closed is None]
        keys = sorted({c.curve for c in self.coins.values()} | {p.curve for p in live})
        if not keys or not self.sol_usd:
            return
        try:
            got = await self.accounts(keys)
        except Exception as exc:
            self.stats["rpc_error"] += 1
            log.warning("coin5: curve poll failed (%s)", exc)
            return
        now = time.monotonic()
        for c in list(self.coins.values()):
            acc = got.get(c.curve)
            cv = parse_curve(acc[0]) if acc else None
            if cv is not None:
                self.on_curve(c, cv, now)
            else:
                self.step_coin(c, now)
        for p in live:
            acc = got.get(p.curve)
            cv = parse_curve(acc[0]) if acc else None
            if cv is not None:
                self.on_pos_curve(p, cv, now)
            else:
                self.step_pos(p, now)

    def forget(self, now: float) -> None:
        """Stop reading coins nothing is waiting on any more."""
        for m, c in list(self.coins.items()):
            if c.all_due is not None and now - c.created > self.s.coin5_latency_s + 60:
                c.all_due = None                     # never visible at our RPC
            waiting = (c.all_due is not None or c.fresh_due is not None or c.fresh_checking
                       or c.filt_state in ("watch", "checking", "due"))
            if c.filt_state == "watch" and now - c.created > self.s.coin5_watch_s:
                waiting = False
            if not waiting:
                del self.coins[m]

    # ---- persistence -----------------------------------------------------------------------------------------------
    def _feat(self, p: Pos) -> dict[str, Any]:
        return {**p.features, "curve": p.curve, "tokens0": p.tokens0, "tokens": p.tokens,
                "capital_back": p.capital_back}

    async def flush(self, session) -> None:
        from app import paper_switches

        await paper_switches.refresh(session)
        s = self.s
        for p in self.opened:
            row = PaperPosition(strategy=p.strategy, chain=Chain.solana, token_address=p.mint, symbol=p.symbol,
                                trigger=p.why[:160], status="open", size_usd=s.coin5_size_usd, entry_time=p.wall,
                                entry_price=p.market, fill_price=s.coin5_size_usd / p.tokens0, tp_pct=s.coin5_tp_pct,
                                sl_pct=0.0, max_hold_minutes=max(int(s.coin5_idle_s // 60), 1),
                                remaining_frac=1.0, proceeds_usd=0.0, features=self._feat(p))
            session.add(row)
            await session.flush()
            p.row = row.id
        self.opened.clear()
        for p in self.closed:
            row = await session.get(PaperPosition, p.row) if p.row else None
            if row is None:
                continue
            c = p.closed or {}
            row.status, row.exit_time, row.exit_reason = "closed", c["exit_wall"], c["reason"]
            row.exit_price = row.last_price = c["exit"]
            row.peak_pct, row.trough_pct = p.peak, p.trough
            row.pnl_usd, row.pnl_pct = c["pnl"], c["pnl_pct"]
            row.proceeds_usd, row.remaining_frac = p.proceeds, 0.0
            row.features = self._feat(p)
            if s.coin5_telegram:
                await self._tell(f"🧪 Paper {p.strategy}: {p.symbol} ({c['reason']}) {c['pnl']:+.2f}$")
        self.closed = [p for p in self.closed if p.row is None]
        stamp = _now()
        for key, p in list(self.pos.items()):
            if p.closed is not None:
                if p not in self.closed:
                    del self.pos[key]
                continue
            if p.row is None:
                continue
            row = await session.get(PaperPosition, p.row)
            mkt = self.market(p.v_tok, p.v_sol)
            if row is None or mkt is None:
                continue
            pnl = self.open_value(p) - s.coin5_size_usd
            row.last_price, row.last_priced_at = mkt, stamp
            row.peak_pct, row.trough_pct = p.peak, p.trough
            row.pnl_usd, row.pnl_pct = pnl, pnl / s.coin5_size_usd * 100
            if p.dirty:
                p.dirty = False
                row.remaining_frac = p.tokens / p.tokens0
                row.proceeds_usd = p.proceeds
                row.features = self._feat(p)
                if s.coin5_telegram:
                    await self._tell(f"🧪 Paper {p.strategy}: {p.symbol} رأس المال رجع "
                                     f"(${p.proceeds:.2f})، الباقي {row.remaining_frac * 100:.0f}%")
        await session.commit()

    async def seed_creators(self, session) -> None:
        """coin5_fresh after a restart: who launched what in the creator window, from coin5_all's own rows (it
        stores each coin's creator), so "first coin" still means something."""
        since = _now().timestamp() - self.s.coin5_fresh_creator_window_s
        from datetime import datetime as _dt

        rows = (await session.execute(select(PaperPosition.entry_time, PaperPosition.features).where(
            PaperPosition.strategy == ALL,
            PaperPosition.entry_time >= _dt.fromtimestamp(since, timezone.utc)))).all()
        mono, wall = time.monotonic(), _now()
        got = []
        for at, f in rows:
            who = (f or {}).get("creator")
            if who and at is not None:
                got.append((mono - (wall - at.replace(tzinfo=at.tzinfo or timezone.utc)).total_seconds(), who))
        for t, who in sorted(got):
            self.launches.setdefault(who, deque()).append(t)
        self.seeded = bool(got) and self.s.coin5_all_enabled and self.s.coin5_sample_every <= 1
        log.info("coin5: %d creators from %d coin5_all rows", len(self.launches), len(got))

    async def resume(self, session) -> None:
        rows = (await session.execute(select(PaperPosition).where(
            PaperPosition.strategy.in_(COIN5_STRATEGIES), PaperPosition.status == "open"))).scalars().all()
        for r in rows:
            f = dict(r.features or {})
            if not f.get("curve") or not f.get("tokens0"):
                r.status, r.exit_reason, r.exit_time = "closed", "restart", _now()
                r.exit_price = r.last_price or r.entry_price
                r.pnl_usd, r.pnl_pct = r.pnl_usd or 0.0, r.pnl_pct or 0.0
                continue
            age = (_now() - r.entry_time.replace(tzinfo=r.entry_time.tzinfo or timezone.utc)).total_seconds()
            p = Pos(strategy=r.strategy, mint=r.token_address, symbol=r.symbol, curve=f["curve"], why=r.trigger,
                    at=time.monotonic() - age, wall=r.entry_time, market=r.entry_price, tokens0=float(f["tokens0"]),
                    tokens=float(f.get("tokens", f["tokens0"])), features=f, proceeds=float(r.proceeds_usd or 0.0),
                    capital_back=bool(f.get("capital_back")), peak=r.peak_pct or 0.0, trough=r.trough_pct or 0.0,
                    row=r.id)
            last = r.last_price or r.entry_price
            if last and self.sol_usd:                # the last known price, until the first curve read
                p.v_tok = (CURVE_K * self.sol_usd / last) ** 0.5
                p.v_sol = CURVE_K / p.v_tok
            self.pos[(r.strategy, r.token_address)] = p
        await session.commit()
        if rows:
            log.info("coin5: resumed %d open trades", len(self.pos))

    async def _tell(self, text: str) -> None:
        if not (self.s.telegram_bot_token and self.s.telegram_chat_id and self.http):
            return
        try:
            await self.http.post(f"https://api.telegram.org/bot{self.s.telegram_bot_token}/sendMessage",
                                 json={"chat_id": self.s.telegram_chat_id, "text": text,
                                       "disable_web_page_preview": True})
        except Exception:
            log.warning("coin5: telegram failed", exc_info=True)

    # ---- loop ------------------------------------------------------------------------------------------------------
    async def run_forever(self) -> None:
        if not self.s.coin5_paper_enabled:
            return
        import websockets

        from app.db import SessionLocal

        self.http = httpx.AsyncClient(timeout=15)
        await self.refresh_sol_usd()
        async with SessionLocal() as session:
            await self.resume(session)
            try:
                await self.seed_creators(session)
            except Exception as exc:
                log.warning("coin5: creators not loaded (%s)", exc)
        log.info("coin5: started (RPC %s)", urlparse(self.rpc_url()).hostname)
        backoff = 2.0
        # one price loop for the life of the bot, apart from the feed: started per connection, every feed drop left
        # another one running, and 20 of them polled the RPC into refusing nearly every read (2026-12-16)
        loop = asyncio.create_task(self._keep_loop(SessionLocal))
        try:
            while True:
                try:
                    async with websockets.connect(FEED_URL, ping_interval=20, max_size=2 ** 20) as pp:
                        await pp.send(json.dumps({"method": "subscribeNewToken"}))
                        log.info("coin5: connected to PumpPortal new tokens")
                        backoff = 2.0
                        await self._read(pp)
                    raise ConnectionError("feed closed")     # a clean close: reconnect with the same wait
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("coin5: feed error %s; reconnecting in %.0fs", exc, backoff)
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
                log.exception("coin5: price loop failed; starting it again")
                await asyncio.sleep(2.0)

    async def _read(self, pp) -> None:
        async for raw in pp:
            msg = json.loads(raw)
            if isinstance(msg, dict) and msg.get("txType") == "create":
                self.on_create(msg, time.monotonic())

    async def _loop(self, SessionLocal) -> None:
        last_poll = last_flush = last_stats = last_px = time.monotonic()
        while True:
            await asyncio.sleep(0.5)
            now = time.monotonic()
            if now - last_px >= 60:
                last_px = now
                await self.refresh_sol_usd()
            if now - last_poll >= self.s.coin5_poll_s:
                last_poll = now
                await self.poll()
            if now - last_flush >= 5.0 and (self.opened or self.closed or self.pos):
                last_flush = now
                async with SessionLocal() as session:
                    await self.flush(session)
            if now - last_stats >= 3600:
                last_stats = now
                log.info("coin5: last hour %s (watching %d, open %d)", dict(self.stats), len(self.coins),
                         sum(1 for p in self.pos.values() if p.closed is None))
                self.stats.clear()
