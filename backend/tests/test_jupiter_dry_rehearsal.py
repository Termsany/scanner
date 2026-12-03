"""Dry runs rehearse the real Jupiter path (docs/security/JUPITER_DRY_REHEARSAL.md).

A dry executor with a wallet address runs everything the live path runs before signing: the H1 minimum is present,
the independent quote check (entry and exit rules), Jupiter's swap build, the minimum bound to the evaluated quote
and tx_guard. Then it stops. These tests prove:
- the checks really run in dry mode and refuse what live would refuse (missing or loosened minimum, stale,
  manipulated or unavailable price references, a quote far below the market, a provider that cannot build);
- nothing is ever signed: the executor's key is replaced by an object that fails on any use;
- nothing is ever sent: sendTransaction is refused outright by a dry executor, wherever it comes from.

Network: none (respx mocks the RPC and Jupiter; references are fakes). LIVE_QUOTE_CHECK=enforce is set only on these
throwaway test executors; the shipped default stays shadow.
"""

import asyncio
import time

import httpx
import pytest
import respx

import app.live as live_mod
from app import quote_check as qc
from app.config import Settings
from app.live import JupiterExecutor, JupiterGate, QuoteRefused, SwapError
from app.quote_check import QuoteChecker
from tests.solana_fakes import jupiter_tx
from tests.test_quote_check import BUY, MINT, REFS, S, SELL, SPOT, index, reserves

SOL = "So11111111111111111111111111111111111111112"


class _NoSign:
    """Stands in for the dry executor's keypair: any attempt to sign with it (or read it) fails the test."""

    def __getattr__(self, name):
        raise AssertionError(f"dry run touched the signing key ({name})")

    def __bool__(self):
        return True

    def __iter__(self):
        raise AssertionError("dry run tried to sign")


def _route_for(q, side, lower_min_by=0):
    """The unsigned transaction Jupiter's /swap returns for quote `q` (its minimum = otherAmountThreshold)."""
    ain, aout, slip = int(q["inAmount"]), int(q["outAmount"]), int(q.get("slippageBps", 1_500))
    pair = (SOL, MINT) if side == "buy" else (MINT, SOL)

    def build(kp):
        return jupiter_tx(kp.pubkey(), pair[0], pair[1], ain, max(aout - lower_min_by, 1), slip)
    return build


def _quote(q, *, min_ok=True):
    """A copy of a recorded quote whose otherAmountThreshold matches the route built from it."""
    q = dict(q)
    slip = int(q.get("slippageBps", 1_500))
    if min_ok:
        q["otherAmountThreshold"] = str(int(q["outAmount"]) * (10_000 - slip) // 10_000 - 1)
    return q


def _dry(route, calls, *, swap_status=200, **settings):
    from solders.keypair import Keypair

    kp = Keypair()

    def rpc(req):
        import json as _json

        calls.append(_json.loads(req.content)["method"])
        return httpx.Response(200, json={"result": None})

    def swap(req):
        calls.append("jupiter.swap")
        if swap_status != 200:
            return httpx.Response(swap_status, json={"error": "route not found"})
        return httpx.Response(200, json={"swapTransaction": route(kp), "lastValidBlockHeight": 10**12})

    mock = respx.mock(assert_all_called=False)
    mock.post("https://rpc.test/").mock(side_effect=rpc)
    mock.post("https://jup.test/swap/v1/swap").mock(side_effect=swap)
    mock.post("https://sender.test/").mock(side_effect=lambda req: calls.append("sender") or httpx.Response(200))
    x = JupiterExecutor(Settings(jupiter_api_url="https://jup.test", live_rpc_url="https://rpc.test/",
                                 **settings), live=False, private_key=str(kp))
    assert x.mode == "dry" and x.pubkey == str(kp.pubkey())
    x.kp = _NoSign()
    live_mod.JUPITER = JupiterGate(interval=0)

    async def decimals(mint):
        return 6

    async def sol_price():
        return 150.0

    x.decimals = decimals
    x.sol_price = sol_price
    return x, mock


def _checker(**kw):
    """The real QuoteChecker (assess, budget, timeouts) with fake reference providers."""
    now = time.time()

    async def rpc(http, mint):
        if kw.get("down"):
            raise RuntimeError("rpc down")
        return reserves(spot=kw.get("rpc_spot", SPOT), at=now - kw.get("age", 0))

    async def dex(http, mint):
        if kw.get("down"):
            raise httpx.ConnectError("dexscreener down")
        return index("dexscreener", spot=kw.get("dex_spot", SPOT), at=now - kw.get("age", 0))

    s = S()
    s.live_quote_check_budget_per_minute = 1_000
    return QuoteChecker(s, None, providers={"rpc_reserves": rpc, "dexscreener": dex})


def _buy(x, q):
    async def quote(*a, **k):
        return q
    x.quote = quote
    usd = int(q["inAmount"]) / 1e9 * 150.0            # exactly the quote's input at the faked SOL price
    return x._buy_once(MINT, usd)


def _sell(x, q):
    async def quote(*a, **k):
        return q
    x.quote = quote
    return x._sell_once(MINT, int(q["inAmount"]))


def _run(x, mock, coro_fn):
    async def go():
        try:
            return await coro_fn()
        finally:
            await x.close()
    with mock:
        return asyncio.run(go())


NEVER = {"sendTransaction", "sendBundle", "sender", "simulateTransaction"}


# ---- the rehearsal runs the live path up to signing ------------------------------------------------------------
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_dry_trade_builds_and_validates_the_jupiter_swap_without_signing_or_sending(side, monkeypatch):
    calls: list[str] = []
    q = _quote(BUY if side == "buy" else SELL)
    x, mock = _dry(_route_for(q, side), calls, live_quote_check="enforce")
    monkeypatch.setattr(qc, "CHECKER", _checker())
    seen = {}
    real = x._guard

    async def spy(message, expect):
        seen["min_out"], seen["side"] = expect.min_out, expect.side
        return await real(message, expect)
    x._guard = spy

    fill = _run(x, mock, lambda: _buy(x, q) if side == "buy" else _sell(x, q))
    assert fill.signature.startswith("dry-")
    assert calls.count("jupiter.swap") == 1                       # Jupiter really built the transaction
    assert seen == {"min_out": int(q["otherAmountThreshold"]), "side": side}   # H1: bound to the evaluated quote
    assert not NEVER & set(calls)


def test_rehearse_reports_what_it_checked_and_is_refused_on_a_live_executor(monkeypatch):
    calls: list[str] = []
    q = _quote(BUY)
    x, mock = _dry(_route_for(q, "buy"), calls)
    monkeypatch.setattr(qc, "CHECKER", None)
    out = _run(x, mock, lambda: x.rehearse(q, x._expect("buy", MINT, int(q["inAmount"]) + 1, "jupiter")))
    assert out["sent"] is False and out["signatures"] == 0 and out["min_out"] == int(q["otherAmountThreshold"])

    from solders.keypair import Keypair

    live = JupiterExecutor(Settings(jupiter_api_url="https://jup.test", live_rpc_url="https://rpc.test/"),
                           live=True, private_key=str(Keypair()))
    with pytest.raises(SwapError, match="dry runs only"):
        asyncio.run(live.rehearse(q, live._expect("buy", MINT, 1, "jupiter")))
    asyncio.run(live.close())


# ---- H1: minimum output -----------------------------------------------------------------------------------------
def test_dry_buy_refuses_a_quote_without_a_minimum_output(monkeypatch):
    calls: list[str] = []
    q = dict(BUY)
    q.pop("otherAmountThreshold", None)
    x, mock = _dry(_route_for(_quote(BUY), "buy"), calls)
    monkeypatch.setattr(qc, "CHECKER", None)
    with pytest.raises(SwapError, match="no minimum output"):
        _run(x, mock, lambda: _buy(x, q))
    assert "jupiter.swap" not in calls and not NEVER & set(calls)


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_dry_trade_refuses_a_built_route_with_a_lower_minimum_than_the_quote(side, monkeypatch):
    calls: list[str] = []
    q = _quote(BUY if side == "buy" else SELL)
    loosen = int(q["outAmount"]) // 2                              # the builder quietly halves the minimum
    x, mock = _dry(_route_for(q, side, lower_min_by=loosen), calls)
    monkeypatch.setattr(qc, "CHECKER", None)
    with pytest.raises(SwapError, match="minimum output"):
        _run(x, mock, lambda: _buy(x, q) if side == "buy" else _sell(x, q))
    assert calls.count("jupiter.swap") == 1 and not NEVER & set(calls)


# ---- independent quote validation: entry and exit rules ---------------------------------------------------------
CASES = {
    # name: (checker kwargs, quote scale, entry refused?, exit refused?)
    "agreeing references": ({}, 1.0, False, False),
    "stale references": ({"age": 600}, 1.0, True, False),            # unverified: entry closed, exit open
    "providers unavailable": ({"down": True}, 1.0, True, False),
    "manipulated reference": ({"dex_spot": SPOT * 3}, 1.0, True, False),   # disagree: unverified
    "quote far below the market": ({}, 0.4, True, True),               # shown too low: refused on exit too
}


@pytest.mark.parametrize("name", list(CASES))
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_quote_check_enforces_entry_and_exit_rules_in_dry_runs(name, side, monkeypatch):
    kw, scale, entry_refused, exit_refused = CASES[name]
    calls: list[str] = []
    q = dict(BUY if side == "buy" else SELL)
    q["outAmount"] = str(int(int(q["outAmount"]) * scale))
    q = _quote(q)
    x, mock = _dry(_route_for(q, side), calls, live_quote_check="enforce")
    monkeypatch.setattr(qc, "CHECKER", _checker(**kw))
    refused = entry_refused if side == "buy" else exit_refused
    if refused:
        with pytest.raises(QuoteRefused, match="quote check refused"):
            _run(x, mock, lambda: _buy(x, q) if side == "buy" else _sell(x, q))
        assert "jupiter.swap" not in calls                       # refused before the swap is even built
    else:
        fill = _run(x, mock, lambda: _buy(x, q) if side == "buy" else _sell(x, q))
        assert fill.signature.startswith("dry-") and calls.count("jupiter.swap") == 1
    assert not NEVER & set(calls)


def test_enforce_with_no_running_checker_closes_entries_and_lets_exits_go(monkeypatch):
    monkeypatch.setattr(qc, "CHECKER", None)
    calls: list[str] = []
    q = _quote(BUY)
    x, mock = _dry(_route_for(q, "buy"), calls, live_quote_check="enforce")
    with pytest.raises(QuoteRefused, match="not running"):
        _run(x, mock, lambda: _buy(x, q))
    calls2: list[str] = []
    qs = _quote(SELL)
    x2, mock2 = _dry(_route_for(qs, "sell"), calls2, live_quote_check="enforce")
    assert _run(x2, mock2, lambda: _sell(x2, qs)).signature.startswith("dry-")
    assert not NEVER & set(calls + calls2)


def test_shipped_default_is_shadow_and_shadow_never_blocks_a_dry_trade(monkeypatch):
    assert Settings().live_quote_check == "shadow"
    calls: list[str] = []
    q = dict(BUY)
    q["outAmount"] = str(int(q["outAmount"]) * 4 // 10)             # would be refused under enforce
    q = _quote(q)
    x, mock = _dry(_route_for(q, "buy"), calls)
    monkeypatch.setattr(qc, "CHECKER", _checker())
    assert _run(x, mock, lambda: _buy(x, q)).signature.startswith("dry-")


# ---- a provider that cannot build -------------------------------------------------------------------------------
def test_jupiter_swap_build_unavailable_fails_the_dry_trade_as_it_would_the_live_one(monkeypatch):
    calls: list[str] = []
    q = _quote(BUY)
    x, mock = _dry(_route_for(q, "buy"), calls, swap_status=400)
    monkeypatch.setattr(qc, "CHECKER", None)
    with pytest.raises(SwapError, match="swap build failed"):
        _run(x, mock, lambda: _buy(x, q))
    assert not NEVER & set(calls)


def test_jupiter_answering_garbage_is_refused(monkeypatch):
    calls: list[str] = []
    q = _quote(BUY)
    x, mock = _dry(lambda kp: "bm90IGEgdHJhbnNhY3Rpb24=", calls)
    monkeypatch.setattr(qc, "CHECKER", None)
    with pytest.raises(SwapError, match="no transaction"):
        _run(x, mock, lambda: _buy(x, q))
    assert not NEVER & set(calls)


# ---- nothing can be sent from a dry executor --------------------------------------------------------------------
def test_dry_executor_refuses_every_way_of_sending(monkeypatch):
    calls: list[str] = []
    q = _quote(BUY)
    x, mock = _dry(_route_for(q, "buy"), calls)
    monkeypatch.setattr(qc, "CHECKER", None)
    x.sender_url = "https://sender.test/"
    exp = x._expect("buy", MINT, int(q["inAmount"]) + 1, "jupiter")

    async def attempts():
        out = []
        for name, fn in [
            ("rpc sendTransaction", lambda: x._rpc("sendTransaction", ["AA==", {}])),
            ("rpc sendBundle", lambda: x._rpc("sendBundle", [["AA=="]])),
            ("sender", lambda: x._send_sender("AA==")),
            ("_send", lambda: x._send(q, exp, sim=(0, 1.0))),
            ("broadcast_transfer", lambda: x.broadcast_transfer("AA==", "SIG", None, wait_s=0.0)),
        ]:
            try:
                await fn()
                out.append((name, "went through"))
            except SwapError as exc:
                out.append((name, str(exc)))
        return out

    got = _run(x, mock, attempts)
    for name, res in got:
        if name == "broadcast_transfer":
            continue                                   # never raises by design; its send is refused inside
        assert "dry run" in res and "refused" in res, (name, res)
    assert not NEVER & set(calls)                       # not one send reached the (mocked) network


def test_dry_account_without_a_wallet_address_keeps_the_quote_only_dry_run(monkeypatch):
    calls: list[str] = []
    q = _quote(BUY)
    x, mock = _dry(_route_for(q, "buy"), calls)
    x.pubkey = None
    monkeypatch.setattr(qc, "CHECKER", None)
    assert _run(x, mock, lambda: _buy(x, q)).signature.startswith("dry-")
    assert "jupiter.swap" not in calls


def test_rehearsal_can_be_switched_off(monkeypatch):
    calls: list[str] = []
    q = _quote(BUY)
    x, mock = _dry(_route_for(q, "buy"), calls, live_dry_rehearse_jupiter=False)
    monkeypatch.setattr(qc, "CHECKER", None)
    assert _run(x, mock, lambda: _buy(x, q)).signature.startswith("dry-")
    assert "jupiter.swap" not in calls
