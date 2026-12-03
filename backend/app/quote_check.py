"""Independent quote check: defence in depth behind the H1 fix (security follow-up, Phase 10).

H1 binds the built swap to the quote we evaluated. That does not help if the quote itself is wrong: a compromised
or broken aggregator API could answer with a bad quote and a transaction that matches it. This module compares a
Jupiter quote with prices that do NOT come from Jupiter before the swap is built:

* **reserves** (executable): the coin's own pump.fun bonding curve, or its canonical PumpSwap pool, read over our
  RPC (app/pool_prices.py). The output for OUR size is computed with the pool's own constant-product math, so the
  estimate includes price impact.
* **index** (not executable): DexScreener and GeckoTerminal pair prices. A chart price is never treated as an
  executable quote. It is used only with its liquidity: the trade is priced against a virtual constant-product pool
  of that depth, and a trade too large for the depth is refused.
* Jupiter's own price API is the same origin as the quote, so it never counts as evidence.

Rules (`assess`, pure, every refusal carries its reason):

1. References older than `max_ref_age_s`, malformed, or (index) thinner than `min_liquidity_sol` are dropped.
2. Enough independent evidence = one reserves reference, or index references from two different providers.
   Anything less: refused (fail closed). One provider alone is never trusted.
3. The references must agree within `ref_disagree_bps`. If they don't, one is stale or manipulated: refused.
4. Size: a trade above `max_liquidity_share` of an index reference's quote-side depth is refused.
5. The quote must not be more than `max_dev_bps` below the median size-aware estimate (entry and exit have their
   own limits), nor more than `max_over_bps` above it (a stale reference, or a quote that is wrong upwards).

Exits (sells) differ, because being stuck in a falling coin also costs money:

* when the coin's on-chain reserves are readable they alone price the exit. Index prices lag a fast fall, so they
  are neither averaged in nor allowed to refuse the exit by disagreeing or by their depth;
* a sell quote ABOVE the estimate is not refused (we would only get more; the on-chain minimum still binds);
* `Verdict.code` says why a check failed, so the caller can tell "shown to be too low" (`below`) from "could not be
  verified" (UNVERIFIED), which `LIVE_QUOTE_CHECK_EXIT_FAIL_OPEN` lets through on exits.

Providers are called under a per-provider budget (`ProviderBudget`). Over budget, the provider is simply missing,
and rule 2 decides. Modes: off, shadow (log the verdict, never block; the default), enforce (a refusal stops the
trade). Nothing here signs or sends anything.
"""

from __future__ import annotations

import asyncio
import logging
import math
import statistics
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

log = logging.getLogger("quote_check")

CHECKER: "QuoteChecker | None" = None   # set by the live worker at start (LIVE_QUOTE_CHECK shadow / enforce)

SOL_MINT = "So11111111111111111111111111111111111111112"
SAME_ORIGIN = frozenset({"jupiter"})             # the quote's own vendor: never evidence against it
PUMP_FEE = 0.0125                                # pump.fun curve fee (~1.25 % incl. creator fee), conservative
AMM_FEE = 0.0030                                 # PumpSwap / generic AMM pool fee used for estimates
# failures that mean "could not be verified", as opposed to "shown to be wrong" (below / above / bad_quote)
UNVERIFIED = frozenset({"insufficient", "disagree", "size", "no_price"})


@dataclass(frozen=True)
class Reference:
    source: str                    # "rpc_reserves", "dexscreener", "geckoterminal", ...
    kind: str                      # "reserves" (executable math) | "index" (chart price + depth)
    observed_at: float             # unix seconds when we read it
    sol_reserve: float = 0.0       # reserves: SOL side (incl. virtual reserves); index: unused
    token_reserve: float = 0.0     # reserves: token side
    price_sol: float = 0.0         # index: SOL per whole token
    liquidity_sol: float = 0.0     # index: total pool depth in SOL (both sides)
    fee: float = AMM_FEE

    def spot(self) -> float | None:
        if self.kind == "reserves":
            return self.sol_reserve / self.token_reserve if self.sol_reserve > 0 and self.token_reserve > 0 else None
        return self.price_sol if self.price_sol > 0 else None

    def pool(self) -> tuple[float, float] | None:
        """(SOL side, token side) of the pool used for the size-aware estimate."""
        if self.kind == "reserves":
            return (self.sol_reserve, self.token_reserve) if self.spot() else None
        if not self.spot() or self.liquidity_sol <= 0:
            return None
        q = self.liquidity_sol / 2
        return q, q / self.price_sol

    def expected_out(self, side: str, amount_in: float) -> float | None:
        """Constant-product output for `amount_in` (buy: SOL in, tokens out; sell: tokens in, SOL out)."""
        p = self.pool()
        if p is None or amount_in <= 0:
            return None
        x_sol, y_tok = p
        dx = amount_in * (1 - self.fee)
        if side == "buy":
            return y_tok * dx / (x_sol + dx)
        return x_sol * dx / (y_tok + dx)


@dataclass(frozen=True)
class Limits:
    max_dev_bps: int = 1_500
    max_over_bps: int = 5_000
    ref_disagree_bps: int = 2_000
    max_ref_age_s: float = 30.0
    min_liquidity_sol: float = 5.0
    max_liquidity_share: float = 0.2

    @classmethod
    def for_side(cls, s: Any, side: str) -> "Limits":
        return cls(max_dev_bps=int(s.live_quote_check_buy_max_dev_bps if side == "buy"
                                   else s.live_quote_check_sell_max_dev_bps),
                   max_over_bps=int(s.live_quote_check_max_over_bps),
                   ref_disagree_bps=int(s.live_quote_check_ref_disagree_bps),
                   max_ref_age_s=float(s.live_quote_check_max_ref_age_s),
                   min_liquidity_sol=float(s.live_quote_check_min_liquidity_sol),
                   max_liquidity_share=float(s.live_quote_check_max_liquidity_share))


@dataclass
class Verdict:
    ok: bool
    reasons: list[str] = field(default_factory=list)
    code: str = ""                 # "ok", "below", "above", "bad_quote", or one of UNVERIFIED
    expected_out: float | None = None
    used: list[str] = field(default_factory=list)
    dropped: dict[str, str] = field(default_factory=dict)

    def text(self) -> str:
        return "; ".join(self.reasons) or "ok"


def _finite_pos(*xs: float) -> bool:
    return all(isinstance(x, (int, float)) and math.isfinite(x) and x >= 0 for x in xs)


def assess(side: str, amount_in: float, quoted_out: float, refs: list[Reference], lim: Limits,
           now: float | None = None) -> Verdict:
    """amount_in / quoted_out in whole units (SOL, tokens). See the module docstring for the rules."""
    now = time.time() if now is None else now
    v = Verdict(ok=False)
    if side not in ("buy", "sell"):
        v.reasons.append(f"unknown side {side!r}")
        v.code = "bad_quote"
        return v
    if not _finite_pos(amount_in, quoted_out) or amount_in <= 0 or quoted_out <= 0:
        v.reasons.append("quote has no usable amounts")
        v.code = "bad_quote"
        return v

    usable: list[Reference] = []
    for r in refs:
        name = r.source
        if r.source in SAME_ORIGIN:
            v.dropped[name] = "same origin as the quote"
        elif not _finite_pos(r.sol_reserve, r.token_reserve, r.price_sol, r.liquidity_sol, r.observed_at) \
                or r.spot() is None or r.pool() is None:
            v.dropped[name] = "malformed"
        elif now - r.observed_at > lim.max_ref_age_s or r.observed_at - now > 5:
            v.dropped[name] = f"stale ({now - r.observed_at:.0f} s old)"
        elif r.kind == "index" and r.liquidity_sol < lim.min_liquidity_sol:
            v.dropped[name] = f"thin ({r.liquidity_sol:.2f} SOL depth)"
        elif r.kind not in ("reserves", "index"):
            v.dropped[name] = "unknown kind"
        else:
            usable.append(r)

    reserves = [r for r in usable if r.kind == "reserves"]
    index_sources = {r.source for r in usable if r.kind == "index"}
    if not reserves and len(index_sources) < 2:
        v.reasons.append("not enough independent price evidence (need the coin's on-chain reserves, or two "
                         f"independent index prices; have {sorted({r.source for r in usable}) or 'none'})")
        v.code = "insufficient"
        return v
    if side == "sell" and reserves:
        # exit: fresh on-chain reserves price it; a lagging chart must not keep us in a falling coin
        for r in usable:
            if r.kind == "index":
                v.dropped[r.source] = "not used for an exit (the on-chain reserves price it)"
        usable = reserves
    v.used = [r.source for r in usable]

    spots = [r.spot() for r in usable]
    mid = statistics.median(spots)
    spread = (max(spots) - min(spots)) / mid * 10_000
    if spread > lim.ref_disagree_bps:
        v.reasons.append(f"reference prices disagree by {spread:.0f} bps (> {lim.ref_disagree_bps}): "
                         "one is stale or manipulated")
        v.code = "disagree"
        return v

    sol_size = amount_in if side == "buy" else amount_in * mid
    for r in usable:
        if r.kind == "index":
            depth = r.liquidity_sol / 2
            if sol_size > lim.max_liquidity_share * depth:
                v.reasons.append(f"trade of {sol_size:.3f} SOL is too large for {r.source}'s depth "
                                 f"({depth:.2f} SOL a side)")
                v.code = "size"
                return v

    outs = [o for r in usable if (o := r.expected_out(side, amount_in)) is not None and o > 0]
    if not outs:
        v.reasons.append("no reference could price this size")
        v.code = "no_price"
        return v
    exp = statistics.median(outs)
    v.expected_out = exp
    floor = exp * (10_000 - lim.max_dev_bps) / 10_000
    ceiling = exp * (10_000 + lim.max_over_bps) / 10_000
    if quoted_out < floor:
        v.reasons.append(f"quote {quoted_out:.6g} is {(1 - quoted_out / exp) * 100:.1f} % below the independent "
                         f"estimate {exp:.6g} (limit {lim.max_dev_bps / 100:.1f} %)")
        v.code = "below"
    elif quoted_out > ceiling:
        v.reasons.append(f"quote {quoted_out:.6g} is {(quoted_out / exp - 1) * 100:.1f} % above the independent "
                         f"estimate {exp:.6g}: a reference is stale or the quote is wrong"
                         + (" (not blocking an exit: the on-chain minimum still binds)" if side == "sell" else ""))
        v.code = "above"
        v.ok = side == "sell"
    else:
        v.ok, v.code = True, "ok"
    return v


# ---- provider budget ----------------------------------------------------------------------------------------
class ProviderBudget:
    """At most `per_minute` calls per provider in any rolling minute; over budget the call is skipped (never
    waited for: a swap does not stall on a reference)."""

    def __init__(self, per_minute: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.per_minute = max(0, int(per_minute))
        self.clock = clock
        self.calls: dict[str, list[float]] = {}

    def try_take(self, provider: str) -> bool:
        now = self.clock()
        xs = [t for t in self.calls.get(provider, []) if now - t < 60.0]
        if len(xs) >= self.per_minute:
            self.calls[provider] = xs
            return False
        xs.append(now)
        self.calls[provider] = xs
        return True


# ---- reference providers (each returns a Reference or None; never raises) ----------------------------------
Provider = Callable[[Any, str], Awaitable["Reference | None"]]


def parse_dexscreener(pairs: Any, mint: str, now: float) -> Reference | None:
    """Deepest SOL-quoted pair of the coin from DexScreener's /tokens/v1/solana/{mint} answer."""
    best: Reference | None = None
    for p in pairs if isinstance(pairs, list) else []:
        try:
            if (p.get("baseToken") or {}).get("address") != mint or (p.get("quoteToken") or {}).get("address") != SOL_MINT:
                continue
            price = float(p["priceNative"])
            usd = float(p.get("priceUsd") or 0)
            liq_usd = float((p.get("liquidity") or {}).get("usd") or 0)
            if price <= 0 or usd <= 0 or liq_usd <= 0:
                continue
            liq_sol = liq_usd / (usd / price)          # USD per SOL = priceUsd / priceNative
        except (TypeError, ValueError, KeyError, ZeroDivisionError):
            continue
        r = Reference("dexscreener", "index", now, price_sol=price, liquidity_sol=liq_sol)
        if best is None or r.liquidity_sol > best.liquidity_sol:
            best = r
    return best


def parse_gecko(body: Any, mint: str, now: float) -> Reference | None:
    """Deepest SOL-quoted pool from GeckoTerminal's /networks/solana/tokens/{mint}/pools answer."""
    best: Reference | None = None
    for p in (body or {}).get("data", []) if isinstance(body, dict) else []:
        try:
            a = p.get("attributes") or {}
            rel = p.get("relationships") or {}
            base = ((rel.get("base_token") or {}).get("data") or {}).get("id", "")
            quote = ((rel.get("quote_token") or {}).get("data") or {}).get("id", "")
            if base != f"solana_{mint}" or quote != f"solana_{SOL_MINT}":
                continue
            price = float(a["base_token_price_native_currency"])
            liq_usd = float(a.get("reserve_in_usd") or 0)
            usd = float(a.get("base_token_price_usd") or 0)
            if price <= 0 or usd <= 0 or liq_usd <= 0:
                continue
            liq_sol = liq_usd / (usd / price)
        except (TypeError, ValueError, KeyError, ZeroDivisionError):
            continue
        r = Reference("geckoterminal", "index", now, price_sol=price, liquidity_sol=liq_sol)
        if best is None or r.liquidity_sol > best.liquidity_sol:
            best = r
    return best


def reserves_from_book(book: Any, now: float) -> Reference | None:
    """A Reference from app.pool_prices.Book (curve: virtual reserves; amm: vaults + virtual quote reserve)."""
    if book is None:
        return None
    v = book.values
    if book.kind == "curve" and v.get("vsol") and v.get("vtok"):
        return Reference("rpc_reserves", "reserves", now, sol_reserve=float(v["vsol"]),
                         token_reserve=float(v["vtok"]), fee=PUMP_FEE)
    if book.kind == "amm" and v.get("base"):
        sol = float(v.get("quote", 0.0)) + float(v.get("vq", 0.0))
        if sol > 0:
            return Reference("rpc_reserves", "reserves", now, sol_reserve=sol, token_reserve=float(v["base"]))
    return None


class QuoteChecker:
    """Gathers references under the budget and assesses a Jupiter quote. `providers` can be replaced in tests."""

    def __init__(self, s: Any, http: Any, providers: dict[str, Provider] | None = None,
                 budget: ProviderBudget | None = None, gecko_try_take: Callable[[], Awaitable[bool]] | None = None):
        self.s, self.http = s, http
        self.budget = budget or ProviderBudget(int(getattr(s, "live_quote_check_budget_per_minute", 30)))
        self.gecko_try_take = gecko_try_take
        if providers is None:
            providers = {"rpc_reserves": self._rpc_reserves, "dexscreener": self._dexscreener}
            if gecko_try_take is not None:            # only under the server-wide GeckoTerminal budget (same IP)
                providers["geckoterminal"] = self._gecko
        self.providers: dict[str, Provider] = providers

    @property
    def mode(self) -> str:
        m = str(getattr(self.s, "live_quote_check", "shadow") or "off").lower()
        return m if m in ("off", "shadow", "enforce") else "enforce"     # a typo must not switch the check off

    async def references(self, mint: str) -> tuple[list[Reference], dict[str, str]]:
        missing: dict[str, str] = {}

        async def one(name: str, fn: Provider) -> Reference | None:
            if not self.budget.try_take(name):
                missing[name] = "over budget"
                return None
            try:
                r = await asyncio.wait_for(fn(self.http, mint), float(getattr(self.s, "live_quote_check_timeout_s", 3.0)))
            except Exception as exc:  # noqa: BLE001 - a failing provider is just missing evidence
                missing[name] = f"error: {type(exc).__name__}"
                return None
            if r is None:
                missing[name] = "no data"
            return r

        got = await asyncio.gather(*(one(n, f) for n, f in self.providers.items()))
        return [r for r in got if r is not None], missing

    async def check(self, side: str, mint: str, amount_in: float, quoted_out: float) -> Verdict:
        refs, missing = await self.references(mint)
        v = assess(side, amount_in, quoted_out, refs, Limits.for_side(self.s, side))
        v.dropped.update(missing)
        return v

    # -- the real providers -----------------------------------------------------------------------------------
    async def _rpc_reserves(self, http: Any, mint: str) -> Reference | None:
        from app.pool_prices import PoolPrices

        book = await PoolPrices(self.s).resolve(http, mint)
        return reserves_from_book(book, time.time())

    async def _dexscreener(self, http: Any, mint: str) -> Reference | None:
        r = await http.get(f"https://api.dexscreener.com/tokens/v1/solana/{mint}", timeout=5)
        return parse_dexscreener(r.json(), mint, time.time()) if r.status_code == 200 else None

    async def _gecko(self, http: Any, mint: str) -> Reference | None:
        if self.gecko_try_take is not None and not await self.gecko_try_take():
            return None                               # the server-wide GeckoTerminal quota is used up
        r = await http.get(f"https://api.geckoterminal.com/api/v2/networks/solana/tokens/{mint}/pools", timeout=5)
        return parse_gecko(r.json(), mint, time.time()) if r.status_code == 200 else None
