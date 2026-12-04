"""The isolated dry-rehearsal tool (app/dry_rehearsal.py, docs/security/ISOLATED_DRY_REHEARSAL.md).

It runs JupiterExecutor.rehearse (the live path up to signing) on demand, with only a public address. These tests
prove it really runs the pre-sign checks (a loosened minimum is refused, a failed build is refused), and that it
never signs, never sends and never opens a database session. Network: none (respx).
"""

import asyncio
from pathlib import Path

import httpx
import pytest
import respx
from solders.keypair import Keypair

import app.live as live_mod
from app import dry_rehearsal
from app.config import Settings
from app.live import JupiterExecutor, JupiterGate
from tests.solana_fakes import jupiter_tx
from tests.test_jupiter_dry_rehearsal import _quote
from tests.test_quote_check import BUY, MINT, SELL

SOL = "So11111111111111111111111111111111111111112"
SENDING = {"sendTransaction", "sendBundle", "sendRawTransaction", "simulateTransaction"}


def _setup(*, lower_min_by=0.0, swap_status=200):
    wallet = str(Keypair().pubkey())                 # a public address only: no key exists in the executor
    calls: list[str] = []
    qb, qs = _quote(BUY), _quote(SELL)

    def quote(req):
        calls.append("jupiter.quote")
        return httpx.Response(200, json=qb if req.url.params["inputMint"] == SOL else qs)

    def swap(req):
        import json as _json

        calls.append("jupiter.swap")
        if swap_status != 200:
            return httpx.Response(swap_status, json={"error": "route not found"})
        q = _json.loads(req.content)["quoteResponse"]
        assert _json.loads(req.content)["userPublicKey"] == wallet
        buy = q["inputMint"] == SOL
        pair = (SOL, MINT) if buy else (MINT, SOL)
        tx = jupiter_tx(wallet, pair[0], pair[1], int(q["inAmount"]),
                        max(int(int(q["outAmount"]) * (1 - lower_min_by)), 1), int(q.get("slippageBps", 1_500)))
        return httpx.Response(200, json={"swapTransaction": tx, "lastValidBlockHeight": 10**12})

    def rpc(req):
        import json as _json

        calls.append(_json.loads(req.content)["method"])
        return httpx.Response(200, json={"result": None})

    mock = respx.mock(assert_all_called=False)
    mock.get("https://jup.test/swap/v1/quote").mock(side_effect=quote)
    mock.post("https://jup.test/swap/v1/swap").mock(side_effect=swap)
    mock.post("https://rpc.test/").mock(side_effect=rpc)
    x = JupiterExecutor(Settings(jupiter_api_url="https://jup.test", live_rpc_url="https://rpc.test/"), live=False)
    x.pubkey = wallet
    live_mod.JUPITER = JupiterGate(interval=0)

    async def sol_price():
        return 150.0

    x.sol_price = sol_price
    usd = int(qb["inAmount"]) / 1e9 * 150.0
    return x, mock, calls, usd, int(qs["inAmount"])


def _go(x, mock, *args):
    async def run():
        try:
            return await dry_rehearsal.rehearse(x, *args)
        finally:
            await x.close()
    with mock:
        return asyncio.run(run())


def test_buy_and_sell_pass_the_real_checks_without_signing_or_sending():
    x, mock, calls, usd, sell_raw = _setup()
    res = _go(x, mock, MINT, usd, sell_raw, None)
    assert [r["side"] for r in res] == ["buy", "sell"]
    assert all(r["ok"] and r["signatures"] == 0 and r["sent"] is False and r["min_out"] for r in res), res
    assert calls.count("jupiter.swap") == 2
    assert not SENDING & set(calls)
    assert x.kp is None


def test_a_loosened_minimum_is_refused_like_live():
    x, mock, calls, usd, sell_raw = _setup(lower_min_by=0.05)
    res = _go(x, mock, MINT, usd, sell_raw, None)
    assert not any(r["ok"] for r in res)
    assert all("refused" in r and r["refused"] for r in res)
    assert not SENDING & set(calls)


def test_a_failed_swap_build_is_a_refusal_not_a_crash():
    x, mock, calls, usd, _ = _setup(swap_status=500)
    res = _go(x, mock, MINT, usd, None, None)
    assert len(res) == 1 and not res[0]["ok"] and "swap build failed" in res[0]["refused"]


def test_refuses_an_executor_that_is_live_or_holds_a_key():
    kp = Keypair()
    x = JupiterExecutor(Settings(jupiter_api_url="https://jup.test"), live=False, private_key=str(kp))
    with pytest.raises(SystemExit):
        asyncio.run(dry_rehearsal.rehearse(x, MINT, 5.0, None, None))
    asyncio.run(x.close())


@pytest.mark.parametrize("argv", [
    ["--wallet", "not-an-address", "--mint", MINT],
    ["--wallet", MINT, "--mint", MINT, "--usd", "0"],
    ["--wallet", MINT, "--mint", MINT, "--usd", "1000"],
    ["--wallet", MINT, "--mint", MINT, "--sell-raw", "-1"],
    # a 64-byte secret key in base58 is not a public address: refused before anything runs
    ["--wallet", str(Keypair()), "--mint", MINT],
])
def test_bad_arguments_exit_2(argv):
    assert dry_rehearsal.main(argv) == 2


def test_the_tool_never_touches_the_database_or_keys():
    src = (Path(__file__).parents[1] / "app" / "dry_rehearsal.py").read_text()
    for w in ("SessionLocal", "AsyncSession", "from app.db", "redis", "private_key=", "load_keypair", "live=True", "set_paused",
              "_send(", "_send_tx", "sendTransaction"):
        assert w not in src, w
    assert "JupiterExecutor(s, live=False)" in src
