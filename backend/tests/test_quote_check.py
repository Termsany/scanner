"""Independent quote check (app/quote_check.py): a Jupiter quote is compared with prices that do not come from
Jupiter before the swap is built. Recorded Jupiter quotes (tests/fixtures/solana_tx/recorded.json) against mocked
providers; nothing touches the network and nothing is signed or sent."""

import asyncio
import json
import time
from pathlib import Path

import pytest

from app import quote_check as qc
from app.quote_check import Limits, ProviderBudget, QuoteChecker, Reference, assess

FX = Path(__file__).parent / "fixtures"
REC = {f["label"]: f for f in json.loads((FX / "solana_tx" / "recorded.json").read_text())["fixtures"]}
REFS = json.loads((FX / "quote_check" / "references.json").read_text())
MINT = REFS["mint"]
NOW = 1_800_000_000.0
SPOT = 1.33e-6
BUY = REC["jup_buy_Gma2G6"]["quote"]
SELL = REC["jup_sell_Gma2G6"]["quote"]
BUY_IN, BUY_OUT = int(BUY["inAmount"]) / 1e9, int(BUY["outAmount"]) / 1e6          # 0.05 SOL -> ~37,283 tokens
SELL_IN, SELL_OUT = int(SELL["inAmount"]) / 1e6, int(SELL["outAmount"]) / 1e9      # 1,000 tokens -> ~0.00131 SOL
BUY_LIM = Limits(max_dev_bps=1_500)
SELL_LIM = Limits(max_dev_bps=2_500)


def reserves(spot=SPOT, sol=40.0, at=NOW):
    return Reference("rpc_reserves", "reserves", at, sol_reserve=sol, token_reserve=sol / spot, fee=qc.PUMP_FEE)


def index(source, spot=SPOT, liq=80.0, at=NOW):
    return Reference(source, "index", at, price_sol=spot, liquidity_sol=liq)


# ---- the rules -----------------------------------------------------------------------------------------------
def test_recorded_buy_and_sell_quotes_pass_against_the_coins_own_reserves():
    v = assess("buy", BUY_IN, BUY_OUT, [reserves()], BUY_LIM, now=NOW)
    assert v.ok, v.reasons
    assert v.expected_out == pytest.approx(BUY_OUT, rel=0.02)
    v = assess("sell", SELL_IN, SELL_OUT, [reserves()], SELL_LIM, now=NOW)
    assert v.ok, v.reasons


def test_recorded_quotes_pass_against_two_independent_index_prices():
    refs = [index("dexscreener"), index("geckoterminal", spot=1.34e-6)]
    assert assess("buy", BUY_IN, BUY_OUT, refs, BUY_LIM, now=NOW).ok
    assert assess("sell", SELL_IN, SELL_OUT, refs, SELL_LIM, now=NOW).ok


@pytest.mark.parametrize("side,amount,out,lim", [("buy", BUY_IN, BUY_OUT, BUY_LIM), ("sell", SELL_IN, SELL_OUT, SELL_LIM)])
def test_a_quote_far_below_the_independent_estimate_is_refused(side, amount, out, lim):
    v = assess(side, amount, out * 0.6, [reserves(), index("dexscreener")], lim, now=NOW)
    assert not v.ok and "below the independent estimate" in v.text()


def test_entry_and_exit_have_their_own_limits():
    # 20 % low: refused on entry (15 %), accepted on exit (25 %, being stuck in a falling coin also costs)
    assert not assess("buy", BUY_IN, BUY_OUT * 0.8, [reserves()], BUY_LIM, now=NOW).ok
    assert assess("sell", SELL_IN, SELL_OUT * 0.8, [reserves()], SELL_LIM, now=NOW).ok


def test_one_index_provider_alone_is_never_enough():
    v = assess("buy", BUY_IN, BUY_OUT, [index("dexscreener")], BUY_LIM, now=NOW)
    assert not v.ok and "not enough independent price evidence" in v.text()
    # two answers from the SAME provider are still one provider
    v = assess("buy", BUY_IN, BUY_OUT, [index("dexscreener"), index("dexscreener")], BUY_LIM, now=NOW)
    assert not v.ok and "not enough" in v.text()


def test_jupiters_own_price_never_counts_as_evidence():
    v = assess("buy", BUY_IN, BUY_OUT, [index("jupiter"), index("dexscreener")], BUY_LIM, now=NOW)
    assert not v.ok and v.dropped["jupiter"] == "same origin as the quote"


def test_no_evidence_at_all_fails_closed():
    v = assess("buy", BUY_IN, BUY_OUT, [], BUY_LIM, now=NOW)
    assert not v.ok and "not enough" in v.text()


def test_stale_and_future_dated_references_are_dropped():
    v = assess("buy", BUY_IN, BUY_OUT, [reserves(at=NOW - 120), index("dexscreener"), index("geckoterminal", at=NOW + 600)],
               BUY_LIM, now=NOW)
    assert not v.ok and "stale" in v.dropped["rpc_reserves"] and "stale" in v.dropped["geckoterminal"]


def test_thin_index_liquidity_is_not_evidence():
    v = assess("buy", BUY_IN, BUY_OUT, [index("dexscreener", liq=1.0), index("geckoterminal")], BUY_LIM, now=NOW)
    assert not v.ok and v.dropped["dexscreener"].startswith("thin")


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.0, 0.0])
def test_malformed_references_are_dropped(bad):
    v = assess("buy", BUY_IN, BUY_OUT, [index("dexscreener", spot=bad), index("geckoterminal")], BUY_LIM, now=NOW)
    assert not v.ok and v.dropped["dexscreener"] == "malformed"


def test_references_that_disagree_are_refused_as_stale_or_manipulated():
    # the on-chain reserves say one price, a chart says 40 % more: someone is wrong, so nobody is trusted
    v = assess("buy", BUY_IN, BUY_OUT, [reserves(), index("dexscreener", spot=SPOT * 1.4)], BUY_LIM, now=NOW)
    assert not v.ok and "disagree" in v.text()


def test_a_quote_far_above_every_reference_is_refused():
    v = assess("buy", BUY_IN, BUY_OUT * 2, [reserves(), index("dexscreener")], BUY_LIM, now=NOW)
    assert not v.ok and "above the independent estimate" in v.text()


def test_the_estimate_includes_price_impact_for_our_size():
    small = reserves(sol=40.0).expected_out("buy", 0.05)
    big = reserves(sol=40.0).expected_out("buy", 8.0)
    assert big / 8.0 < small / 0.05 * 0.85        # a 8 SOL buy gets clearly fewer tokens per SOL
    # quoting the big buy at the small buy's rate (no impact) is refused as too good to be true
    v = assess("buy", 8.0, small / 0.05 * 8.0 * 1.6, [reserves(sol=40.0)], BUY_LIM, now=NOW)
    assert not v.ok


def test_a_trade_too_large_for_the_index_depth_is_refused():
    refs = [index("dexscreener", liq=10.0), index("geckoterminal", liq=10.0)]    # 5 SOL a side
    v = assess("buy", 2.0, 2.0 / SPOT * 0.7, refs, BUY_LIM, now=NOW)
    assert not v.ok and "too large" in v.text()


@pytest.mark.parametrize("amount,out", [(0, 1), (1, 0), (float("nan"), 1), (1, float("inf")), (-1, 5)])
def test_unusable_quote_amounts_are_refused(amount, out):
    assert not assess("buy", amount, out, [reserves()], BUY_LIM, now=NOW).ok


# ---- parsers (synthetic answers in the providers' shapes) ------------------------------------------------------
def test_dexscreener_takes_the_deepest_sol_pair_of_the_coin_only():
    r = qc.parse_dexscreener(REFS["dexscreener"], MINT, NOW)
    assert r.source == "dexscreener" and r.kind == "index"
    assert r.price_sol == pytest.approx(1.33e-6) and r.liquidity_sol == pytest.approx(80.0)
    assert qc.parse_dexscreener(REFS["dexscreener"], "OtherMint", NOW) is None
    assert qc.parse_dexscreener({"error": "x"}, MINT, NOW) is None


def test_gecko_takes_the_sol_pool_of_the_coin_only():
    r = qc.parse_gecko(REFS["geckoterminal"], MINT, NOW)
    assert r.source == "geckoterminal" and r.price_sol == pytest.approx(1.34e-6)
    assert r.liquidity_sol == pytest.approx(15800.5 / 200, rel=1e-6)
    assert qc.parse_gecko(None, MINT, NOW) is None


def test_reserves_from_curve_and_pumpswap_books():
    from app.pool_prices import Book

    c = qc.reserves_from_book(Book(MINT, "curve", ["c"], {"vsol": 40.0, "vtok": 40.0 / SPOT}), NOW)
    assert c.kind == "reserves" and c.spot() == pytest.approx(SPOT) and c.fee == qc.PUMP_FEE
    a = qc.reserves_from_book(Book(MINT, "amm", ["b", "q", "p"], {"base": 1e7, "quote": 10.0, "vq": 3.3}), NOW)
    assert a.sol_reserve == pytest.approx(13.3) and a.spot() == pytest.approx(13.3e-7)
    assert qc.reserves_from_book(None, NOW) is None


def test_the_recorded_parsers_agree_with_the_recorded_quote():
    refs = [qc.parse_dexscreener(REFS["dexscreener"], MINT, NOW), qc.parse_gecko(REFS["geckoterminal"], MINT, NOW)]
    assert assess("buy", BUY_IN, BUY_OUT, refs, BUY_LIM, now=NOW).ok


# ---- gathering under a budget, failures are missing evidence --------------------------------------------------
class S:
    live_quote_check = "enforce"
    live_quote_check_buy_max_dev_bps = 1_500
    live_quote_check_sell_max_dev_bps = 2_500
    live_quote_check_max_over_bps = 5_000
    live_quote_check_ref_disagree_bps = 2_000
    live_quote_check_max_ref_age_s = 30.0
    live_quote_check_min_liquidity_sol = 5.0
    live_quote_check_max_liquidity_share = 0.2
    live_quote_check_budget_per_minute = 2
    live_quote_check_timeout_s = 0.2


def _providers(calls, **kw):
    async def rpc(http, mint):
        calls.append("rpc")
        if kw.get("rpc_fails"):
            raise RuntimeError("rpc down")
        return reserves(at=time.time())

    async def dex(http, mint):
        calls.append("dex")
        if kw.get("dex_hangs"):
            await asyncio.sleep(5)
        return qc.parse_dexscreener(REFS["dexscreener"], mint, time.time())

    return {"rpc_reserves": rpc, "dexscreener": dex}


def test_checker_passes_the_recorded_quote_with_working_providers():
    calls = []
    chk = QuoteChecker(S(), None, providers=_providers(calls))
    v = asyncio.run(chk.check("buy", MINT, BUY_IN, BUY_OUT))
    assert v.ok and sorted(calls) == ["dex", "rpc"]


def test_a_failing_rpc_leaves_one_chart_price_and_the_check_fails_closed():
    calls = []
    chk = QuoteChecker(S(), None, providers=_providers(calls, rpc_fails=True))
    v = asyncio.run(chk.check("buy", MINT, BUY_IN, BUY_OUT))
    assert not v.ok and v.dropped["rpc_reserves"].startswith("error") and "not enough" in v.text()


def test_a_hanging_provider_times_out_instead_of_stalling_the_trade():
    calls = []
    chk = QuoteChecker(S(), None, providers=_providers(calls, dex_hangs=True))
    v = asyncio.run(chk.check("buy", MINT, BUY_IN, BUY_OUT))
    assert v.ok and v.dropped["dexscreener"] == "error: TimeoutError" and v.used == ["rpc_reserves"]


def test_provider_budget_is_enforced_and_over_budget_is_missing_evidence():
    clock = [0.0]
    budget = ProviderBudget(2, clock=lambda: clock[0])
    calls = []
    chk = QuoteChecker(S(), None, providers=_providers(calls), budget=budget)
    for _ in range(2):
        assert asyncio.run(chk.check("buy", MINT, BUY_IN, BUY_OUT)).ok
    v = asyncio.run(chk.check("buy", MINT, BUY_IN, BUY_OUT))
    assert not v.ok and v.dropped == {"rpc_reserves": "over budget", "dexscreener": "over budget"}
    assert len(calls) == 4                           # the third check called nobody
    clock[0] = 61.0
    assert asyncio.run(chk.check("buy", MINT, BUY_IN, BUY_OUT)).ok


def test_gecko_is_only_used_under_the_shared_budget():
    assert "geckoterminal" not in QuoteChecker(S(), None).providers

    async def no_slot():
        return False

    chk = QuoteChecker(S(), None, gecko_try_take=no_slot)
    assert "geckoterminal" in chk.providers
    assert asyncio.run(chk._gecko(None, MINT)) is None          # no slot: not called at all (http is None)


@pytest.mark.parametrize("mode,expected", [("off", "off"), ("shadow", "shadow"), ("ENFORCE", "enforce"),
                                           ("enforcee", "enforce"), ("", "off")])
def test_mode_typos_never_switch_the_check_off(mode, expected):
    s = S()
    s.live_quote_check = mode
    assert QuoteChecker(s, None, providers={}).mode == expected


# ---- wiring in app.live: before the swap is built ----------------------------------------------------------------
def _exec(mode, sends):
    from tests.solana_fakes import jupiter_tx
    from tests.test_security_phase2 import MINT as M
    from tests.test_security_phase2 import SOL, _jup_exec

    x, kp, mock = _jup_exec(lambda k: jupiter_tx(k.pubkey(), SOL, M, 100), sends, live_quote_check=mode)

    async def decimals(mint):
        return 6

    x.decimals = decimals
    return x, mock, M


def _quote():
    return {"inAmount": "100", "outAmount": "5000", "otherAmountThreshold": "1"}


class _Refuse:
    code = "below"

    async def check(self, side, mint, amount_in, out):
        return qc.Verdict(ok=False, reasons=[f"quote 1 is 99.0 % below the independent estimate 100"], code=self.code)


class _Unverified(_Refuse):
    code = "insufficient"


def test_enforce_refuses_before_the_swap_is_even_built(monkeypatch):
    from app.live import SwapError

    sends = []
    x, mock, mint = _exec("enforce", sends)
    monkeypatch.setattr(qc, "CHECKER", _Refuse())

    async def go():
        try:
            await x._send(_quote(), x._expect("buy", mint, 1_000, "jupiter"), sim=(0, 1.0))
        finally:
            await x.close()

    with mock:
        with pytest.raises(SwapError, match="quote check refused: quote 1 is 99.0 % below"):
            asyncio.run(go())
    assert "sendTransaction" not in sends and "simulateTransaction" not in sends


def test_enforce_without_a_running_checker_fails_closed(monkeypatch):
    from app.live import SwapError

    sends = []
    x, mock, mint = _exec("enforce", sends)
    monkeypatch.setattr(qc, "CHECKER", None)

    async def go():
        try:
            await x._send(_quote(), x._expect("buy", mint, 1_000, "jupiter"), sim=(0, 1.0))
        finally:
            await x.close()

    with mock:
        with pytest.raises(SwapError, match="not running"):
            asyncio.run(go())
    assert "sendTransaction" not in sends


def test_shadow_logs_a_refusal_but_never_blocks_or_delays(monkeypatch, caplog):
    import logging

    sends = []
    x, mock, mint = _exec("shadow", sends)
    monkeypatch.setattr(qc, "CHECKER", _Refuse())

    async def go():
        try:
            await x._quote_check(_quote(), x._expect("buy", mint, 1_000, "jupiter"))   # returns at once
            await asyncio.sleep(0.05)                                                     # the background verdict
        finally:
            await x.close()

    with caplog.at_level(logging.WARNING, logger="live"), mock:
        asyncio.run(go())
    assert any("quote check shadow buy" in r.getMessage() for r in caplog.records)


def test_a_quote_without_its_own_minimum_is_refused_before_building():
    from app.live import SwapError

    sends = []
    x, mock, mint = _exec("off", sends)

    async def go():
        try:
            await x._send({"inAmount": "100", "outAmount": "5000"}, x._expect("buy", mint, 1_000, "jupiter"),
                          sim=(0, 1.0))
        finally:
            await x.close()

    with mock:
        with pytest.raises(SwapError, match="no minimum output"):
            asyncio.run(go())
    assert "sendTransaction" not in sends


def test_off_mode_skips_the_check(monkeypatch):
    sends = []
    x, mock, mint = _exec("off", sends)
    monkeypatch.setattr(qc, "CHECKER", _Refuse())

    async def go():
        try:
            await x._quote_check(_quote(), x._expect("buy", mint, 1_000, "jupiter"))
        finally:
            await x.close()

    with mock:
        asyncio.run(go())



# ---- exits: availability (a stuck exit in a falling coin costs money too) ---------------------------------------
def test_an_exit_is_priced_by_the_on_chain_reserves_not_a_lagging_chart():
    # the coin fell 40 %: the reserves already show it, DexScreener still shows the old price
    fallen = SPOT * 0.6
    out = reserves(spot=fallen).expected_out("sell", SELL_IN)
    refs = [reserves(spot=fallen), index("dexscreener", spot=SPOT), index("geckoterminal", spot=SPOT)]
    v = assess("sell", SELL_IN, out, refs, SELL_LIM, now=NOW)
    assert v.ok and v.code == "ok", v.reasons
    assert v.used == ["rpc_reserves"] and "not used for an exit" in v.dropped["dexscreener"]
    # the same disagreement on an ENTRY is still refused
    v = assess("buy", BUY_IN, BUY_OUT, refs, BUY_LIM, now=NOW)
    assert not v.ok and v.code == "disagree"


def test_an_exit_is_not_refused_for_a_thin_chart_when_the_reserves_price_it():
    refs = [reserves(), index("dexscreener", liq=6.0), index("geckoterminal", liq=6.0)]
    big = 5_000_000.0                                              # ~6.6 SOL of tokens, above 20 % of 3 SOL
    out = reserves().expected_out("sell", big)
    assert assess("sell", big, out, refs, SELL_LIM, now=NOW).ok
    assert assess("sell", big, out, refs[1:], SELL_LIM, now=NOW).code == "size"     # chart only: unverified


def test_an_exit_quote_that_is_too_low_is_still_refused_against_the_reserves():
    v = assess("sell", SELL_IN, SELL_OUT * 0.5, [reserves(), index("dexscreener", spot=SPOT * 3)], SELL_LIM, now=NOW)
    assert not v.ok and v.code == "below"


def test_an_exit_quote_above_the_estimate_is_logged_but_not_refused():
    v = assess("sell", SELL_IN, SELL_OUT * 2, [reserves()], SELL_LIM, now=NOW)
    assert v.ok and v.code == "above" and "not blocking an exit" in v.text()


@pytest.mark.parametrize("refs,code", [([], "insufficient"), ([index("dexscreener")], "insufficient"),
                                       ([index("dexscreener"), index("geckoterminal", spot=SPOT * 2)], "disagree")])
def test_codes_separate_unverified_from_shown_wrong(refs, code):
    v = assess("sell", SELL_IN, SELL_OUT, refs, SELL_LIM, now=NOW)
    assert not v.ok and v.code == code and code in qc.UNVERIFIED


def _qc_sell(x, mint):
    return x._quote_check({"inAmount": "1000000000", "outAmount": "1300000", "otherAmountThreshold": "1"},
                          x._expect("sell", mint, 1_000_000_000, "jupiter", in_amount=1_000_000_000))


@pytest.mark.parametrize("checker,fail_open,refused", [
    (_Unverified(), True, False),     # could not be verified: the exit still goes (with a warning)
    (None, True, False),              # the check is not running: the exit still goes
    (_Refuse(), True, True),          # shown too low: refused even with fail-open
    (_Unverified(), False, True),     # fail-open turned off: strict fail closed on exits too
    (None, False, True),
])
def test_enforce_on_exits(monkeypatch, caplog, checker, fail_open, refused):
    import logging

    from app.live import QuoteRefused

    sends = []
    x, mock, mint = _exec("enforce", sends)
    x.s.live_quote_check_exit_fail_open = fail_open
    monkeypatch.setattr(qc, "CHECKER", checker)

    async def go():
        try:
            await _qc_sell(x, mint)
        finally:
            await x.close()

    with caplog.at_level(logging.WARNING, logger="live"), mock:
        if refused:
            with pytest.raises(QuoteRefused):
                asyncio.run(go())
        else:
            asyncio.run(go())
            assert any("exit sent unverified" in r.getMessage() for r in caplog.records)


def test_entries_never_fail_open(monkeypatch):
    from app.live import QuoteRefused

    sends = []
    x, mock, mint = _exec("enforce", sends)
    x.s.live_quote_check_exit_fail_open = True
    monkeypatch.setattr(qc, "CHECKER", _Unverified())

    async def go():
        try:
            await x._quote_check(_quote(), x._expect("buy", mint, 1_000, "jupiter"))
        finally:
            await x.close()

    with mock, pytest.raises(QuoteRefused, match="quote check refused"):
        asyncio.run(go())


def test_a_refused_jupiter_exit_sells_through_pumpportal_instead(monkeypatch):
    """The Jupiter sell quote is shown too low: the exit is not stuck, it goes through PumpPortal, whose price
    comes from simulating its own transaction (not from Jupiter)."""
    import app.live as live_mod
    from app.live import QuoteRefused

    sends = []
    x, mock, _ = _exec("enforce", sends)
    mint = "Gma2G6pump"
    x.s.live_best_route_sells = False
    bal = {"tok": 1_000}
    sent = []

    async def const(v):
        return v

    async def quote(*a, **k):
        return {"inAmount": "1000", "outAmount": "1", "otherAmountThreshold": "1"}

    async def send(q, expect, sim=None):
        raise QuoteRefused("quote check refused: quote 1 is 99.0 % below the independent estimate 100")

    async def offer(*a, **k):
        return b"tx", "signed", 0.5, object()

    async def send_tx(tx, signed_b64=None, expect=None):
        sent.append(signed_b64)
        bal["tok"] = 0
        return "PPSIG", True

    async def token_balance(m):
        return bal["tok"]

    async def no_sleep(_):
        return None

    x.sol_price = lambda: const(150.0)
    x.sol_balance = lambda: const(1.0)
    x.token_balance = token_balance
    x.quote = quote
    x._send = send
    x._sell_direct_offer = offer
    x._send_tx = send_tx
    monkeypatch.setattr(live_mod.asyncio, "sleep", no_sleep)

    async def go():
        try:
            return await x._sell_once(mint, 1_000)
        finally:
            await x.close()

    with mock:
        fill = asyncio.run(go())
    assert sent == ["signed"] and fill.route == "pumpportal" and fill.signature == "PPSIG"


def test_a_refused_jupiter_exit_without_a_pumpportal_route_is_reported():
    from app.live import QuoteRefused

    sends = []
    x, mock, _ = _exec("enforce", sends)
    x.s.live_best_route_sells = False

    async def const(v):
        return v

    async def quote(*a, **k):
        return {"inAmount": "1000", "outAmount": "1", "otherAmountThreshold": "1"}

    async def send(q, expect, sim=None):
        raise QuoteRefused("quote check refused: shown too low")

    x.sol_price = lambda: const(150.0)
    x.sol_balance = lambda: const(1.0)
    x.token_balance = lambda m: const(1_000)
    x.quote = quote
    x._send = send

    async def go():
        try:
            return await x._sell_once("NotAPumpCoin111", 1_000)
        finally:
            await x.close()

    with mock, pytest.raises(QuoteRefused):
        asyncio.run(go())
