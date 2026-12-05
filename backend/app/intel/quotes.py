"""Read-only execution quotes for research (Phase 9). EXPERIMENTAL; off by default (INTEL_QUOTES_ENABLED).

What it is: an HTTP GET to a public quote endpoint (Jupiter's keyless `lite-api.jup.ag/swap/v1/quote`) for an
entry (SOL -> token) and, when a route exists, the matching exit (token -> SOL), so research knows the executable
price impact, route, fees and round-trip cost of a research-sized position.

What it can never do: this module has no key, no wallet, no signer and no transaction code. It never calls
`/swap` (which builds a transaction), never sends anything to an RPC, and imports nothing from the live trader
(tests/test_quote_client.py checks all of that). It does not read JUPITER_API_KEY: the research worker's environment
holds no API key at all (app.intel.worker_env refuses one).

Shared budget: every call takes a slot from the Redis SharedBudget "jupiter_quote" (per minute, with a reserve).
The live trader uses the same provider from the same host with its own limiter, so research keeps well below the
public limit (default 6 / minute) and stops for the breaker's cool-down at the first 429.

States, never guessed: OK, NO_ROUTE (the provider answered: no route), UNAVAILABLE (timeout / error / bad answer),
BUDGET (no slot this minute), BREAKER_OPEN, UNSUPPORTED_CHAIN (EVM chains: no keyless quote provider), DISABLED.
A chart price is never used in place of a quote.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable

log = logging.getLogger("app.intel.quotes")

WSOL = "So11111111111111111111111111111111111111112"
LAMPORTS = 1_000_000_000
QUOTE_PATH = "/swap/v1/quote"           # read-only; /swap (transaction building) is never called
STATES = ("OK", "NO_ROUTE", "UNAVAILABLE", "BUDGET", "BREAKER_OPEN", "UNSUPPORTED_CHAIN", "DISABLED")

HttpGet = Callable[[str, dict[str, Any], float], Awaitable[tuple[int, Any]]]


def _f(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and abs(x) != float("inf") else None


def summarize(q: dict[str, Any], in_mint: str) -> dict[str, Any]:
    """The parts of a Jupiter quote research needs, as plain numbers. Fees are only counted when paid in the input
    mint (others cannot be priced without a second price, which would be a chart price)."""
    in_amt, out_amt = int(q["inAmount"]), int(q["outAmount"])
    thr = q.get("otherAmountThreshold")
    plan = q.get("routePlan") or []
    fee_in = sum(int((leg.get("swapInfo") or {}).get("feeAmount") or 0) for leg in plan
                 if (leg.get("swapInfo") or {}).get("feeMint") == in_mint)
    fees_other = sum(1 for leg in plan if (leg.get("swapInfo") or {}).get("feeMint") not in (None, in_mint)
                     and int((leg.get("swapInfo") or {}).get("feeAmount") or 0) > 0)
    impact = _f(q.get("priceImpactPct"))
    return {"in_amount": in_amt, "out_amount": out_amt,
            "price_impact_pct": None if impact is None else round(impact * 100, 4),   # Jupiter: a fraction
            "route": [(leg.get("swapInfo") or {}).get("label") for leg in plan],
            "hops": len(plan),
            "fee_pct": round(fee_in / in_amt * 100, 4) if in_amt and not fees_other else None,
            "fees_unpriced_legs": fees_other,
            "slippage_bps": q.get("slippageBps"),
            # worst accepted outcome at that slippage, as a % of the quoted output
            "slippage_allowance_pct": round((out_amt - int(thr)) / out_amt * 100, 4) if thr and out_amt else None,
            "context_slot": q.get("contextSlot")}


class QuoteClient:
    def __init__(self, *, get: HttpGet, budget: Any | None, breaker: Any, base_url: str, timeout_s: float = 4.0,
                 retries: int = 1, cache_ttl_s: float = 20.0, slippage_bps: int = 300,
                 clock: Callable[[], float] = time.time, mono: Callable[[], float] = time.monotonic) -> None:
        self.get, self.budget, self.breaker = get, budget, breaker
        self.base_url = base_url.rstrip("/")
        self.timeout_s, self.retries, self.cache_ttl_s, self.slippage_bps = timeout_s, retries, cache_ttl_s, slippage_bps
        self.clock, self.mono = clock, mono
        self._cache: dict[tuple, tuple[float, dict[str, Any]]] = {}
        self._inflight: dict[tuple, asyncio.Future] = {}
        self.stats: dict[str, int] = {s.lower(): 0 for s in STATES} | {"requests": 0, "cache_hits": 0, "deduped": 0}

    async def _call(self, params: dict[str, Any]) -> tuple[str, dict[str, Any] | None, float | None]:
        """One quote request: (state, quote json, latency ms). Retries transport errors and 5xx `retries` times;
        a 429 opens the breaker at once (never retried: the live trader shares this provider)."""
        if not self.breaker.allow():
            return "BREAKER_OPEN", None, None
        attempt = 0
        while True:
            if self.budget is not None and not await self.budget.try_take("research"):
                return "BUDGET", None, None
            self.stats["requests"] += 1
            t = self.mono()
            try:
                async with asyncio.timeout(self.timeout_s):
                    status, body = await self.get(self.base_url + QUOTE_PATH, params, self.timeout_s)
            except (TimeoutError, OSError, ValueError) as e:
                status, body = None, str(e)
            ms = round((self.mono() - t) * 1000, 1)
            if status == 200 and isinstance(body, dict) and body.get("outAmount"):
                self.breaker.success()
                return "OK", body, ms
            low = str(body).lower()
            if status in (400, 404) and ("route" in low or "tradable" in low):
                self.breaker.success()          # the provider is fine; this token has no route
                return "NO_ROUTE", None, ms
            if status == 429:
                for _ in range(self.breaker.failures_to_open):
                    self.breaker.failure()
                return "UNAVAILABLE", None, ms
            self.breaker.failure()
            attempt += 1
            if attempt > self.retries or not (status is None or (isinstance(status, int) and status >= 500)):
                return "UNAVAILABLE", None, ms

    async def _one(self, in_mint: str, out_mint: str, amount: int) -> dict[str, Any]:
        params = {"inputMint": in_mint, "outputMint": out_mint, "amount": str(int(amount)),
                  "slippageBps": self.slippage_bps, "restrictIntermediateTokens": "true"}
        state, q, ms = await self._call(params)
        out: dict[str, Any] = {"state": state, "latency_ms": ms, "at": self.clock()}
        if q is not None:
            try:
                out.update(summarize(q, in_mint))
            except (KeyError, TypeError, ValueError):
                out["state"] = "UNAVAILABLE"
                out["error"] = "malformed quote"
        return out

    async def entry_exit(self, token: str, size_sol: float) -> dict[str, Any]:
        """Entry SOL -> token, then the exit of exactly what the entry would buy. Round trip = SOL lost."""
        lam = int(size_sol * LAMPORTS)
        entry = await self._one(WSOL, token, lam)
        res: dict[str, Any] = {"provider": "jupiter_lite", "size_sol": size_sol, "entry": entry,
                               "at": entry["at"], "state": entry["state"]}
        if entry["state"] != "OK":
            return res
        ex = await self._one(token, WSOL, entry["out_amount"])
        res["exit"] = ex
        if ex["state"] == "OK" and lam > 0:
            res["round_trip_pct"] = round((1 - ex["out_amount"] / lam) * 100, 4)
        res["route_available"] = True
        res["exit_route_available"] = ex["state"] == "OK" if ex["state"] in ("OK", "NO_ROUTE") else None
        return res

    async def quote(self, chain: str, token: str, size_sol: float, *, sizes: tuple[float, ...] = ()) -> dict[str, Any]:
        """A research quote (cached and de-duplicated per token and size). `sizes` adds entry-only quotes at other
        sizes for the position-size sensitivity, each taking its own budget slot."""
        if chain != "solana":
            self.stats["unsupported_chain"] += 1
            return {"state": "UNSUPPORTED_CHAIN", "at": self.clock(), "provider": None,
                    "reason": "no keyless executable quote provider for this chain"}
        k = (chain, token, round(size_sol, 6), tuple(sizes))
        hit = self._cache.get(k)
        if hit and self.mono() - hit[0] <= self.cache_ttl_s:
            self.stats["cache_hits"] += 1
            return hit[1]
        if k in self._inflight:
            self.stats["deduped"] += 1
            return await asyncio.shield(self._inflight[k])
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._inflight[k] = fut
        try:
            res = await self.entry_exit(token, size_sol)
            if res["state"] == "OK" and sizes:
                sens = []
                for s in sizes:
                    e = await self._one(WSOL, token, int(s * LAMPORTS))
                    sens.append({"size_sol": s, "state": e["state"], "price_impact_pct": e.get("price_impact_pct")})
                res["sensitivity"] = sens
            res = flatten(res)
            self.stats[res["state"].lower()] += 1
            if res["state"] in ("OK", "NO_ROUTE"):
                self._cache[k] = (self.mono(), res)
            fut.set_result(res)
            return res
        except BaseException as e:
            fut.set_exception(e)
            fut.exception()                # retrieved: no "never retrieved" warning when nobody else waits
            raise
        finally:
            self._inflight.pop(k, None)

    def snapshot(self) -> dict[str, Any]:
        return {**self.stats, "breaker": self.breaker.state}


def flatten(res: dict[str, Any]) -> dict[str, Any]:
    """The fields app.intel.alpha.execution reads, at top level (plus the full detail)."""
    e = res.get("entry") or {}
    x = res.get("exit") or {}
    out = dict(res)
    out["price_impact_pct"] = e.get("price_impact_pct")
    out["exit_price_impact_pct"] = x.get("price_impact_pct") if x.get("state") == "OK" else None
    out["fee_pct"] = e.get("fee_pct")
    if res.get("state") == "NO_ROUTE":
        out["route_available"] = False
    return out


def httpx_get(client: Any) -> HttpGet:
    async def get(url: str, params: dict[str, Any], timeout: float) -> tuple[int, Any]:
        r = await client.get(url, params=params, timeout=timeout)
        try:
            body = r.json()
        except ValueError:
            body = r.text[:200]
        return r.status_code, body
    return get


def from_settings(settings: Any, cache: Any, http_client: Any) -> QuoteClient | None:
    if not getattr(settings, "intel_quotes_enabled", False):
        return None
    from app.intel.sm.providers import CircuitBreaker, SharedBudget

    per_min = max(1, int(settings.intel_quotes_per_minute))
    budget = SharedBudget(cache, "jupiter_quote", per_min, 0) if cache is not None else None
    return QuoteClient(get=httpx_get(http_client), budget=budget,
                       breaker=CircuitBreaker(failures_to_open=3, cooldown_s=600.0),
                       base_url=str(getattr(settings, "intel_quotes_url", "https://lite-api.jup.ag")),
                       timeout_s=float(getattr(settings, "intel_quotes_timeout_s", 4.0)))
