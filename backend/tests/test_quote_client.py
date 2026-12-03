"""Read-only research quote client (Phase 9): states, shared budget, breaker, retries, cache and de-duplication,
round-trip cost, its use in execution feasibility, and isolation from every signing / sending path."""

from __future__ import annotations

import asyncio
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.intel import quotes as Q
from app.intel.alpha import config as C
from app.intel.alpha import execution as X
from app.intel.sm.providers import CircuitBreaker

BACKEND = Path(__file__).resolve().parents[1]
TOK = "QuoteTok11111111111111111111111111111111111"
T = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


def jq(in_mint, out_mint, in_amt, out_amt, impact="0.012", fee=None):
    leg = {"swapInfo": {"label": "Pump.fun", "inputMint": in_mint, "outputMint": out_mint, "inAmount": str(in_amt),
                        "outAmount": str(out_amt), "feeAmount": str(fee or in_amt // 100), "feeMint": in_mint},
           "percent": 100}
    return {"inAmount": str(in_amt), "outAmount": str(out_amt), "otherAmountThreshold": str(int(out_amt * 0.97)),
            "priceImpactPct": impact, "routePlan": [leg], "slippageBps": 300, "contextSlot": 123}


class Fake:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls: list[dict] = []

    async def get(self, url, params, timeout):
        assert url.endswith("/swap/v1/quote")
        self.calls.append(dict(params))
        await asyncio.sleep(0)                      # a real request suspends; lets concurrent callers overlap
        a = self.answers.pop(0) if self.answers else (500, "down")
        if isinstance(a, BaseException):
            raise a
        if callable(a):
            return a(params)
        return a


class Budget:
    def __init__(self, n):
        self.n = n

    async def try_take(self, priority="research"):
        self.n -= 1
        return self.n >= 0


def client(fake, budget=None, **kw):
    return Q.QuoteClient(get=fake.get, budget=budget, breaker=CircuitBreaker(failures_to_open=3, cooldown_s=600),
                         base_url="https://quote.test", clock=lambda: T.timestamp(), **kw)


def ok_pair(params):
    if params["inputMint"] == Q.WSOL:
        return 200, jq(Q.WSOL, TOK, int(params["amount"]), 1_000_000_000)
    return 200, jq(TOK, Q.WSOL, int(params["amount"]), 470_000_000, impact="0.02")


def test_entry_and_exit_give_a_round_trip_and_flat_fields_for_execution():
    f = Fake([ok_pair, ok_pair])
    r = asyncio.run(client(f).quote("solana", TOK, 0.5))
    assert r["state"] == "OK" and r["route_available"] and r["exit_route_available"]
    assert r["price_impact_pct"] == 1.2 and r["exit_price_impact_pct"] == 2.0      # fractions -> %
    assert r["round_trip_pct"] == pytest.approx(6.0)                                # 0.5 SOL in, 0.47 back
    assert r["entry"]["fee_pct"] == 1.0 and r["entry"]["slippage_allowance_pct"] == pytest.approx(3.0, abs=0.01)
    assert [c["inputMint"] for c in f.calls] == [Q.WSOL, TOK]
    assert f.calls[1]["amount"] == "1000000000"          # the exit sells exactly what the entry would buy


def test_no_route_is_a_state_not_a_provider_failure():
    f = Fake([(400, {"error": "Could not find any route", "errorCode": "COULD_NOT_FIND_ANY_ROUTE"})])
    c = client(f)
    r = asyncio.run(c.quote("solana", TOK, 0.5))
    assert r["state"] == "NO_ROUTE" and r["route_available"] is False and c.breaker.state == "closed"


def test_429_opens_the_breaker_at_once_and_nothing_more_is_requested():
    f = Fake([(429, "slow down")])
    c = client(f)
    assert asyncio.run(c.quote("solana", TOK, 0.5))["state"] == "UNAVAILABLE"
    assert c.breaker.state == "open"
    assert asyncio.run(c.quote("solana", "Other1111111111111111111111111111111111111", 0.5))["state"] == "BREAKER_OPEN"
    assert len(f.calls) == 1


def test_timeouts_and_5xx_retry_a_bounded_number_of_times():
    f = Fake([TimeoutError(), (503, "x"), ok_pair])
    r = asyncio.run(client(f, retries=1).quote("solana", TOK, 0.5))
    assert r["state"] == "UNAVAILABLE" and len(f.calls) == 2


def test_no_budget_slot_means_no_request():
    f = Fake([ok_pair])
    r = asyncio.run(client(f, budget=Budget(0)).quote("solana", TOK, 0.5))
    assert r["state"] == "BUDGET" and f.calls == []


def test_malformed_answer_is_unavailable_never_a_guess():
    f = Fake([(200, {"outAmount": "5"})])          # no inAmount
    r = asyncio.run(client(f).quote("solana", TOK, 0.5))
    assert r["state"] == "UNAVAILABLE" and r.get("price_impact_pct") is None


def test_evm_chains_are_explicitly_unsupported():
    f = Fake([])
    r = asyncio.run(client(f).quote("ethereum", "0xabc", 0.5))
    assert r["state"] == "UNSUPPORTED_CHAIN" and f.calls == []


def test_concurrent_requests_are_deduplicated_and_answers_cached():
    f = Fake([ok_pair, ok_pair, ok_pair, ok_pair])
    c = client(f)

    async def go():
        a, b = await asyncio.gather(c.quote("solana", TOK, 0.5), c.quote("solana", TOK, 0.5))
        again = await c.quote("solana", TOK, 0.5)
        return a, b, again

    a, b, again = asyncio.run(go())
    assert a is b is again and len(f.calls) == 2 and c.stats["deduped"] == 1 and c.stats["cache_hits"] == 1


def test_size_sensitivity_takes_its_own_requests():
    f = Fake([ok_pair, ok_pair, ok_pair, ok_pair])
    r = asyncio.run(client(f).quote("solana", TOK, 0.5, sizes=(0.25, 1.0)))
    assert [s["size_sol"] for s in r["sensitivity"]] == [0.25, 1.0] and len(f.calls) == 4


# ---- execution feasibility with quote evidence ------------------------------------------------------------------
BODY2 = C.get("av2-prior-2")["body"]


def ex(quote, body=BODY2):
    return X.feasibility({"liquidity_usd": 50_000, "vol_15m_pct": 5.0}, body, chain="solana", curve=None,
                         quote=quote, security={"known": True, "buy_tax": 0, "sell_tax": 0}, sol_usd=150.0,
                         as_of_ts=T.timestamp())


def qd(**kw):
    d = {"state": "OK", "at": T.timestamp() - 5, "price_impact_pct": 1.2, "exit_price_impact_pct": 2.0,
         "round_trip_pct": 6.0, "route_available": True, "exit_route_available": True}
    d.update(kw)
    return d


def test_execution_prefers_the_quoted_round_trip():
    r = ex(qd())
    assert r["basis"] == "quote" and r["quote_round_trip_pct"] == 6.0
    assert r["round_trip_cost_pct"] > 6.0                         # + network fees and delay slippage
    assert r["status"] in ("FEASIBLE", "MARGINAL")


def test_no_route_or_no_exit_route_is_infeasible():
    assert ex(qd(state="NO_ROUTE", route_available=False))["status"] == "INFEASIBLE"
    r = ex(qd(exit_route_available=False))
    assert r["status"] == "INFEASIBLE" and any("no exit route" in x for x in r["reasons"])


def test_quote_lead_is_bounded_and_recorded_and_prior_1_stays_strict():
    r = ex(qd(at=T.timestamp() + 40))
    assert r["basis"] == "quote" and r["quote_lead_s"] == 40.0
    assert ex(qd(at=T.timestamp() + 400))["basis"] != "quote"        # beyond quote_max_lead_s: ignored
    assert ex(qd(at=T.timestamp() + 40), body=C.get("av2-prior-1")["body"])["basis"] != "quote"
    assert C.get("av2-prior-1")["hash"] != C.get("av2-prior-2")["hash"]


def test_stale_quote_falls_back_to_estimates():
    assert ex(qd(at=T.timestamp() - 300))["basis"] == "reported_liquidity"


# ---- isolation ------------------------------------------------------------------------------------------------------
def test_quote_module_has_no_signing_sending_or_key_path():
    src = (BACKEND / "app/intel/quotes.py").read_text(encoding="utf-8")
    code = "\n".join(l for l in src.splitlines() if not l.strip().startswith("#"))
    body = code.split('"""', 2)[2]                                   # skip the module docstring
    for bad in ("sign", "sendTransaction", "Keypair", "private", "jupiter_api_key", "x-api-key", "/swap\"",
                "/swap/v1/swap", "post(", "app.live", "app.wallets", "app.trading"):
        assert bad.lower() not in body.lower(), bad
    assert re.findall(r'QUOTE_PATH = "([^"]+)"', src) == ["/swap/v1/quote"]


def test_quote_client_and_alpha_engine_load_no_trading_or_signing_module():
    code = ("import sys; import app.intel.quotes, app.intel.alpha.engine, app.intel.worker;"
            "bad=[m for m in sys.modules if m in ('app.live','app.eth_trader','app.accounts','app.crypto_keys',"
            "'solders.keypair','nacl.signing') or m.startswith(('app.withdraw','app.trading'))]; print(bad)")
    out = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-500:]
    assert out.stdout.strip() == "[]"
