import asyncio
import tempfile
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.models import Badge, Base, Chain, PaperPosition, Signal, Token, WalletTrade
from app.paper import paper_summary, pnl, process_entries, process_exits

LEADER = "DULX3e6vt1ZpHq3AdCUBZLPZ1CrhApdNKcewMPxZQRXf"
OTHER = "Other1111111111111111111111111111111111111"
MINT = "Mint111111111111111111111111111111111111111"


def _db(body):
    async def go():
        tmp = tempfile.mkdtemp()
        eng = create_async_engine(f"sqlite+aiosqlite:///{tmp}/p.db".replace("\\", "/"))
        async with eng.begin() as c:
            await c.run_sync(Base.metadata.create_all)
        try:
            async with async_sessionmaker(eng, expire_on_commit=False)() as s:
                return await body(s)
        finally:
            await eng.dispose()
    return asyncio.run(go())


def _settings(**kw):
    kw.setdefault("paper_eth_quotes", False)          # no KyberSwap calls from tests
    kw.setdefault("paper_copy_delay_seconds", 0)      # immediate fills, except in the delayed-fill tests
    return Settings(paper_size_usd=100.0, paper_slippage_pct=1.5, paper_mirror_wallets=[LEADER], **kw)


def _trade(i, wallet, side="buy", price=1.0, pct_sold=None, remaining=None, mint=MINT):
    now = datetime.now(timezone.utc)
    return WalletTrade(chain=Chain.solana, wallet=wallet, wallet_label=wallet[:4], token_address=mint, symbol="TOK",
                       tx_hash=f"tx{i}", amount=10, usd_value=500, price_usd=price, side=side, kind=side,
                       pct_sold=pct_sold, remaining_amount=remaining, block_time=now, detected_at=now)


def _prices(table):
    async def fetch(chain, addrs):
        return {a: table[a] for a in addrs if a in table}
    return fetch


def test_pnl_charges_slippage_both_ways():
    usd, pct = pnl(100, 1.0, 1.0, 1.5)
    assert -3.1 < usd < -2.9 and abs(pct - usd) < 1e-9


def test_no_backfill_then_follow_cluster_and_mirror():
    s = _settings()

    async def body(sess):
        sess.add(_trade(1, LEADER))           # before the engine ever ran: not traded
        await sess.commit()
        assert await process_entries(sess, s) == 0
        await sess.commit()

        sess.add(_trade(2, LEADER))
        sess.add(_trade(3, OTHER))
        await sess.commit()
        opened = await process_entries(sess, s)
        await sess.commit()
        rows = (await sess.execute(select(PaperPosition))).scalars().all()
        by = {r.strategy for r in rows}
        # follow (one per token), mirror (leader only), cluster (2 wallets in 10 min, counting the pre-run buy)
        # + the four DULX3e copies (LEADER is DULX3e, its $500 buy fits all)
        assert by == {"wallet_follow", "wallet_mirror", "wallet_cluster", "dulx_all", "dulx_50_1000", "dulx_tp25",
                      "dulx_tp30"} and opened == 7
        assert sum(r.strategy == "wallet_mirror" for r in rows) == 1
        return True

    assert _db(body)


def test_mirror_partial_then_full_sell_and_follow_exit():
    s = _settings()

    async def body(sess):
        await process_entries(sess, s)        # set cursors
        await sess.commit()
        sess.add(_trade(1, LEADER, price=1.0))
        await sess.commit()
        await process_entries(sess, s)
        await sess.commit()

        # leader sells half at 2x
        sess.add(_trade(2, LEADER, side="sell", price=2.0, pct_sold=50.0, remaining=10))
        await sess.commit()
        await process_exits(sess, _prices({MINT: 2.0}), s)
        await sess.commit()
        pos = {p.strategy: p for p in (await sess.execute(select(PaperPosition))).scalars().all()}
        m = pos["wallet_mirror"]
        assert m.status == "open" and abs(m.remaining_frac - 0.5) < 1e-9 and m.proceeds_usd > 90
        assert pos["wallet_follow"].status == "closed" and pos["wallet_follow"].exit_reason == "leader_sold"

        # leader sells the rest at 3x
        sess.add(_trade(3, LEADER, side="sell", price=3.0, pct_sold=100.0, remaining=0))
        await sess.commit()
        await process_exits(sess, _prices({MINT: 3.0}), s)
        await sess.commit()
        await sess.refresh(m)
        assert m.status == "closed" and m.exit_reason == "leader_sold"
        # half at 2x + half at 3x, minus slippage: about +146%
        assert 140 < m.pnl_pct < 150

        summ = await paper_summary(sess, settings=s)
        mir = next(x for x in summ["strategies"] if x["name"] == "wallet_mirror")
        assert mir["closed"] == 1 and mir["wins"] == 1 and summ["mirror_wallets"] == [LEADER]
        return True

    assert _db(body)


def test_mirror_ignores_tp_sl_but_follow_hits_them():
    s = _settings()

    async def body(sess):
        await process_entries(sess, s)
        await sess.commit()
        sess.add(_trade(1, LEADER, price=1.0))
        await sess.commit()
        await process_entries(sess, s)
        await sess.commit()
        await process_exits(sess, _prices({MINT: 1.6}), s)
        await sess.commit()
        pos = {p.strategy: p for p in (await sess.execute(select(PaperPosition))).scalars().all()}
        assert pos["wallet_follow"].exit_reason == "take_profit"
        assert pos["wallet_mirror"].status == "open" and pos["wallet_mirror"].peak_pct > 59
        return True

    assert _db(body)


def test_signal_dulx_only_trades_signals_dulx_bought_in_the_hour_before():
    s = _settings()

    async def body(sess):
        toks = [Token(chain=Chain.solana, address=a, symbol=a[:4]) for a in (MINT, "Mint2", "Mint3")]
        sess.add_all(toks)
        recent = _trade(1, LEADER, mint=MINT)
        recent.block_time -= timedelta(minutes=20)
        old = _trade(2, LEADER, mint="Mint2")
        old.block_time -= timedelta(minutes=90)            # too long before the signal
        other = _trade(3, OTHER, mint="Mint3")             # bought, but not by DULX3e
        sess.add_all([recent, old, other])
        await sess.flush()
        await process_entries(sess, s)                     # cursors start here: those buys are not copied
        await sess.commit()
        for t in toks:
            sess.add(Signal(token_id=t.id, score=76, badge=Badge.moderate, price_usd=1.0, payload={}))
        await sess.commit()
        await process_entries(sess, s)
        await sess.commit()
        rows = (await sess.execute(select(PaperPosition))).scalars().all()
        assert {(r.token_address, r.strategy) for r in rows} == {(MINT, "signal_dulx"), (MINT, "signal_dulx_tight")}
        assert all("after DULX3e bought" in r.trigger for r in rows)
        return True

    assert _db(body)


def test_signals_stop_loss_and_no_price():
    s = _settings(paper_no_price_minutes=60)

    async def body(sess):
        tok = Token(chain=Chain.solana, address=MINT, symbol="TOK")
        tok2 = Token(chain=Chain.solana, address="Mint2", symbol="TWO")
        sess.add_all([tok, tok2])
        await sess.flush()
        await process_entries(sess, s)
        await sess.commit()
        sess.add(Signal(token_id=tok.id, score=86, badge=Badge.strong_alpha, price_usd=1.0, payload={}))
        sess.add(Signal(token_id=tok2.id, score=81, badge=Badge.strong_alpha, price_usd=1.0, payload={}))
        await sess.commit()
        assert await process_entries(sess, s) == 3   # 80 + 85 for TOK, 80 for TWO
        await sess.commit()

        two = (await sess.execute(select(PaperPosition).where(PaperPosition.token_address == "Mint2"))).scalar_one()
        two.last_priced_at = datetime.now(timezone.utc) - timedelta(minutes=61)
        await sess.commit()
        await process_exits(sess, _prices({MINT: 0.7}), s)
        await sess.commit()
        rows = (await sess.execute(select(PaperPosition))).scalars().all()
        reasons = {(r.token_address, r.strategy): r.exit_reason for r in rows}
        assert reasons[(MINT, "signal_80")] == "stop_loss" and reasons[(MINT, "signal_85")] == "stop_loss"
        assert reasons[("Mint2", "signal_80")] == "no_price"
        return True

    assert _db(body)


def _usd_trade(i, usd, **kw):
    t = _trade(i, LEADER, **kw)
    t.usd_value = usd
    return t


def test_dulx_paper_size_filter_and_live_exit_rule():
    s = _settings()

    async def body(sess):
        await process_entries(sess, s)
        await sess.commit()
        sess.add(_usd_trade(1, 500, price=1.0))                       # $500 buy: both strategies
        sess.add(_usd_trade(2, 2000, price=1.0, mint="Big1111"))      # $2000: only dulx_all
        await sess.commit()
        await process_entries(sess, s)
        await sess.commit()
        rows = (await sess.execute(select(PaperPosition).where(
            PaperPosition.strategy.in_(("dulx_all", "dulx_50_1000"))))).scalars().all()
        assert sorted((r.strategy, r.token_address) for r in rows) == [
            ("dulx_50_1000", MINT), ("dulx_all", "Big1111"), ("dulx_all", MINT)]

        # 2x without a leader trim: half out, then the leader's partial sell is ignored, full exit closes
        await process_exits(sess, _prices({MINT: 2.1, "Big1111": 1.0}), s)
        await sess.commit()
        m = next(r for r in rows if r.strategy == "dulx_all" and r.token_address == MINT)
        await sess.refresh(m)
        assert m.exit_mode == "half" and abs(m.remaining_frac - 0.5) < 1e-9 and m.status == "open"
        sess.add(_usd_trade(3, 100, side="sell", price=2.5, pct_sold=40.0, remaining=6))
        await sess.commit()
        await process_exits(sess, _prices({MINT: 2.5, "Big1111": 1.0}), s)
        await sess.commit()
        await sess.refresh(m)
        assert abs(m.remaining_frac - 0.5) < 1e-9 and m.status == "open"
        sess.add(_usd_trade(4, 100, side="sell", price=3.0, pct_sold=100.0, remaining=0))
        await sess.commit()
        await process_exits(sess, _prices({MINT: 3.0, "Big1111": 1.0}), s)
        await sess.commit()
        await sess.refresh(m)
        assert m.status == "closed" and m.exit_reason == "leader_sold" and m.pnl_pct > 100

        # trim before 2x: follow the same share, no 50% at 2x afterwards
        b = next(r for r in rows if r.token_address == "Big1111")
        sess.add(_usd_trade(5, 100, side="sell", price=1.2, pct_sold=30.0, remaining=7, mint="Big1111"))
        await sess.commit()
        await process_exits(sess, _prices({"Big1111": 1.2}), s)
        await sess.commit()
        await sess.refresh(b)
        assert b.exit_mode == "follow" and abs(b.remaining_frac - 0.7) < 1e-9
        await process_exits(sess, _prices({"Big1111": 2.5}), s)
        await sess.commit()
        await sess.refresh(b)
        assert abs(b.remaining_frac - 0.7) < 1e-9                    # no half at 2x in follow mode
        return True

    assert _db(body)


def test_entries_use_the_market_price_now_and_never_below_the_wallet():
    s = _settings()

    async def body(sess):
        await process_entries(sess, s)
        await sess.commit()
        sess.add(_trade(1, LEADER, price=1.0))
        sess.add(_trade(2, OTHER, price=1.0, mint="Cheap111"))
        await sess.commit()
        # a few seconds later: MINT already ran +40%, Cheap111 dipped below the wallet's price
        await process_entries(sess, s, prices=_prices({MINT: 1.4, "Cheap111": 0.8}))
        await sess.commit()
        rows = (await sess.execute(select(PaperPosition).where(PaperPosition.strategy == "wallet_follow"))).scalars().all()
        return {r.token_address: r.entry_price for r in rows}

    got = _db(body)
    assert got[MINT] == 1.4 and got["Cheap111"] == 1.0


def test_follow_sees_a_leader_sell_made_before_the_paper_entry():
    s = _settings()

    async def body(sess):
        await process_entries(sess, s)
        await sess.commit()
        sess.add(_trade(1, LEADER, price=1.0))
        await sess.commit()
        sess.add(_trade(2, LEADER, side="sell", price=1.1, pct_sold=100.0, remaining=0))   # sold right away
        await sess.commit()
        await process_entries(sess, s)            # the paper engine only now opens the buy
        await sess.commit()
        await process_exits(sess, _prices({MINT: 3.0}), s)
        await sess.commit()
        p = (await sess.execute(select(PaperPosition).where(PaperPosition.strategy == "wallet_follow"))).scalars().one()
        return p

    p = _db(body)
    assert p.status == "closed" and p.exit_reason == "leader_sold"     # not a +200% take profit
    assert -4 < p.pnl_pct < 0                                          # in and straight out: fees only


def test_a_wild_price_jump_is_ignored_until_it_repeats():
    """2026-11-23: a wrong pair priced hSOL ($81) at $396,965 and booked +$470k of paper profit."""
    import app.paper as paper

    s = _settings()
    paper._suspect.clear()

    async def body(sess):
        tok = Token(chain=Chain.solana, address=MINT, symbol="TOK")
        sess.add(tok)
        await sess.flush()
        await process_entries(sess, s)
        await sess.commit()
        sess.add(Signal(token_id=tok.id, score=86, badge=Badge.strong_alpha, price_usd=1.0, payload={}))
        await sess.commit()
        await process_entries(sess, s)
        await sess.commit()
        await process_exits(sess, _prices({MINT: 4900.0}), s)    # 4900x: a bad read
        await sess.commit()
        rows = (await sess.execute(select(PaperPosition))).scalars().all()
        assert all(r.status == "open" and r.last_price == 1.0 for r in rows)
        await process_exits(sess, _prices({MINT: 1.05}), s)      # back to normal: nothing happened
        await sess.commit()
        assert all(r.status == "open" for r in rows)
        for _ in range(3):                                       # a real 30x that holds is accepted
            await process_exits(sess, _prices({MINT: 30.0}), s)
            await sess.commit()
        rows = (await sess.execute(select(PaperPosition))).scalars().all()
        return [r.exit_reason for r in rows]

    assert set(_db(body)) == {"take_profit"}


def _sources(table):
    async def fetch(chain, addrs):
        return {a: table[a] for a in addrs if a in table}
    return fetch


def test_a_repeated_jump_needs_the_other_sources_to_agree():
    """2026-11-23: one source priced ZEC (~$800) at $8.2M three reads in a row: +$1.88M of paper profit."""
    import app.paper as paper

    s = _settings()

    def run(sources):
        paper._suspect.clear()

        async def body(sess):
            tok = Token(chain=Chain.solana, address=MINT, symbol="TOK")
            sess.add(tok)
            await sess.flush()
            await process_entries(sess, s)
            await sess.commit()
            sess.add(Signal(token_id=tok.id, score=86, badge=Badge.strong_alpha, price_usd=1.0, payload={}))
            await sess.commit()
            await process_entries(sess, s)
            await sess.commit()
            for _ in range(4):                                   # 9,700x, repeated
                await process_exits(sess, _prices({MINT: 9700.0}), s, _sources({MINT: sources}))
                await sess.commit()
            return [(r.status, r.last_price) for r in (await sess.execute(select(PaperPosition))).scalars().all()]

        return _db(body)

    assert set(run([9650.0, 1.02])) == {("open", 1.0)}              # the other source says ~$1: ignored
    assert set(run([9700.0])) == {("open", 1.0)}                    # only one source: can't confirm it
    assert {st for st, _ in run([9650.0, 9800.0])} == {"closed"}    # both agree: a real move


def test_leader_sold_at_an_absurd_recorded_price_closes_at_the_last_good_one():
    s = _settings()

    async def body(sess):
        await process_entries(sess, s)
        await sess.commit()
        sess.add(_trade(1, OTHER, price=1.0))
        await sess.commit()
        await process_entries(sess, s)
        await sess.commit()
        sess.add(_trade(2, OTHER, side="sell", price=8_000_000.0, pct_sold=100.0, remaining=0))
        await sess.commit()
        await process_exits(sess, _prices({}), s)                # no live price, the trade's own price is absurd
        await sess.commit()
        return (await sess.execute(select(PaperPosition).where(PaperPosition.strategy == "wallet_follow"))).scalars().one()

    p = _db(body)
    assert p.status == "closed" and p.exit_reason == "leader_sold" and p.exit_price == 1.0 and p.pnl_pct < 0


def test_reset_starts_a_strategy_from_zero_and_keeps_its_trades():
    from app.paper import reset_strategy

    s = _settings()

    async def body(sess):
        tok = Token(chain=Chain.solana, address=MINT, symbol="TOK")
        sess.add(tok)
        await sess.flush()
        await process_entries(sess, s)
        await sess.commit()
        sess.add(Signal(token_id=tok.id, score=86, badge=Badge.strong_alpha, price_usd=1.0, payload={}))
        await sess.commit()
        await process_entries(sess, s)
        await sess.commit()
        await process_exits(sess, _prices({MINT: 0.5}), s)       # both signal strategies stop out
        await sess.commit()
        before = {x["name"]: x for x in (await paper_summary(sess, settings=s))["strategies"]}
        await reset_strategy(sess, "signal_80")
        after = {x["name"]: x for x in (await paper_summary(sess, settings=s))["strategies"]}
        kept = len((await sess.execute(select(PaperPosition))).scalars().all())
        return before, after, kept

    before, after, kept = _db(body)
    assert before["signal_80"]["closed"] == 1 and after["signal_80"]["closed"] == 0
    assert after["signal_80"]["realized_usd"] == 0 and after["signal_80"]["reset_at"]
    assert after["signal_85"]["closed"] == 1 and after["signal_85"]["reset_at"] is None   # others untouched
    assert kept == 2                                                                       # nothing deleted


def test_restart_and_feed_lost_closes_count_and_flag_the_strategy():
    s = _settings()
    now = datetime.now(timezone.utc)

    def pos(i, reason, pnl_usd):
        return PaperPosition(strategy="curve_70", chain=Chain.solana, token_address=f"M{i}", symbol="T",
                             trigger="t", status="closed", size_usd=10.0, entry_time=now, entry_price=1.0,
                             fill_price=1.0, tp_pct=0.0, sl_pct=-25.0, max_hold_minutes=60,
                             exit_time=now, exit_reason=reason, pnl_usd=pnl_usd,
                             pnl_pct=pnl_usd * 10, remaining_frac=0.0, proceeds_usd=10.0 + pnl_usd)

    async def body(sess):
        sess.add_all([pos(1, "graduated", 5.0), pos(2, "stop_loss", -2.5),
                      pos(3, "restart", -8.0), pos(4, "feed_lost", 9.0)])
        await sess.commit()
        return next(x for x in (await paper_summary(sess, settings=s))["strategies"] if x["name"] == "curve_70")

    st = _db(body)
    # counted at their last price (leaving them out biases long holds upward), and the strategy is flagged
    assert st["closed"] == 4 and st["interrupted"] == 2 and st["interrupted_pct"] == 50.0 and st["unreliable"]
    assert st["wins"] == 2 and st["win_rate"] == 0.5 and st["realized_usd"] == 3.5
    assert st["invested_usd"] == 40.0 and st["return_pct"] == 8.75 and st["worst_pct"] == -80.0
    assert st["exit_reasons"] == {"graduated": 1, "stop_loss": 1, "restart": 1, "feed_lost": 1}


def test_custom_curve_strategies_show_on_the_paper_page_and_can_be_reset():
    from app.models import CurveCustom
    from app.paper import reset_strategy

    s = _settings()

    async def body(sess):
        row = CurveCustom(level=30.0, exit_at=70.0, sl_pct=-30.0, size_usd=10.0, max_hold_min=60.0)
        sess.add(row)
        await sess.flush()
        row.name = f"cc{row.id}"
        await sess.commit()
        got = {x["name"]: x for x in (await paper_summary(sess, settings=s))["strategies"]}
        await reset_strategy(sess, row.name)                       # custom names can be reset too
        return got[row.name]

    st = _db(body)
    assert st["custom"]["enabled"] and "buy at 30% sold" in st["title"] and "sell all at 70% sold" in st["title"]
    assert st["sl_pct"] == -30.0 and st["tp_pct"] > 150                                  # ~+160% from 30% to 70%


def test_w67q_copies_only_that_wallets_first_buys():
    from app.paper import W67Q

    s = _settings()

    async def body(sess):
        await process_entries(sess, s)                     # cursors
        await sess.commit()
        first = _trade(1, W67Q, mint=MINT)
        first.first_buy = True
        again = _trade(2, W67Q, mint="Mint2")
        again.first_buy = False                            # a second buy of a coin: not a new copy
        other = _trade(3, OTHER, mint="Mint3")
        other.first_buy = True
        sess.add_all([first, again, other])
        await sess.commit()
        await process_entries(sess, s)
        await sess.commit()
        rows = (await sess.execute(select(PaperPosition).where(PaperPosition.strategy.like("w67q%")))).scalars().all()
        assert {(r.token_address, r.strategy) for r in rows} == {(MINT, "w67q_mirror"), (MINT, "w67q_live")}
        return True

    assert _db(body)


def test_w5y9_copies_only_that_wallets_first_buys():
    from app.paper import W5Y9

    s = _settings()

    async def body(sess):
        await process_entries(sess, s)
        await sess.commit()
        first = _trade(1, W5Y9, mint=MINT)
        first.first_buy = True
        other = _trade(2, OTHER, mint="Mint3")
        other.first_buy = True
        sess.add_all([first, other])
        await sess.commit()
        await process_entries(sess, s)
        await sess.commit()
        rows = (await sess.execute(select(PaperPosition).where(PaperPosition.strategy.like("w5y9%")))).scalars().all()
        assert {(r.token_address, r.strategy) for r in rows} == {(MINT, "w5y9_mirror"), (MINT, "w5y9_live")}
        return True

    assert _db(body)


def test_signal_eth_and_gecko_first_filters():
    s = _settings()

    async def body(sess):
        eth = Token(chain=Chain.ethereum, address="0xeth", symbol="ETHT")
        gk = Token(chain=Chain.solana, address="Gecko1", symbol="GK", discovery_sources=["gecko_new"])
        dx = Token(chain=Chain.solana, address="Dex1", symbol="DX", discovery_sources=["dex_profile_latest"])
        sess.add_all([eth, gk, dx])
        await sess.flush()
        await process_entries(sess, s)                 # cursors
        await sess.commit()
        for t in (eth, gk, dx):
            sess.add(Signal(token_id=t.id, score=82, badge=Badge.strong_alpha, price_usd=1.0, payload={}))
        await sess.commit()
        await process_entries(sess, s)
        await sess.commit()
        rows = (await sess.execute(select(PaperPosition).where(
            PaperPosition.strategy.in_(["signal_eth", "signal_gecko_first"])))).scalars().all()
        assert {(r.token_address, r.strategy) for r in rows} == {("0xeth", "signal_eth"), ("Gecko1", "signal_gecko_first")}
        # a second signal on the GeckoTerminal coin, after the first closed: not its first signal, not traded
        for r in rows:
            r.status = "closed"
        await sess.commit()
        sess.add(Signal(token_id=gk.id, score=85, badge=Badge.strong_alpha, price_usd=1.0, payload={}))
        await sess.commit()
        await process_entries(sess, s)
        await sess.commit()
        again = (await sess.execute(select(PaperPosition).where(PaperPosition.strategy == "signal_gecko_first",
                                                                PaperPosition.status == "open"))).scalars().all()
        assert again == []
        return True

    assert _db(body)


def test_signal_eth_charges_gas_and_tax_and_skips_honeypots():
    from app.paper import _value

    s = _settings()

    async def body(sess):
        ok = Token(chain=Chain.ethereum, address="0xtax", symbol="TAX", buy_tax=5.0, sell_tax=10.0)
        hp = Token(chain=Chain.ethereum, address="0xhp", symbol="HP", is_honeypot=True)
        sess.add_all([ok, hp])
        await sess.flush()
        await process_entries(sess, s)                 # cursors
        await sess.commit()
        for t in (ok, hp):
            sess.add(Signal(token_id=t.id, score=85, badge=Badge.strong_alpha, price_usd=1.0, payload={}))
        await sess.commit()
        await process_entries(sess, s)
        await sess.commit()
        rows = (await sess.execute(select(PaperPosition).where(PaperPosition.strategy == "signal_eth"))).scalars().all()
        assert [r.token_address for r in rows] == ["0xtax"]          # the honeypot is skipped
        p = rows[0]
        size, gas, slip = s.paper_size_usd, s.paper_eth_gas_usd, s.paper_slippage_pct
        tokens = (size - gas) * 0.95 / (1 + slip / 100)
        assert abs(size / p.fill_price - tokens) < 1e-9
        # flat price: lose slippage twice, both taxes and two gas fees
        want = tokens * (1 - slip / 100) * 0.90 - gas
        assert abs(_value(p, 1.0, s) - want) < 1e-9
        # signal_80 on the same coin pays slippage only
        p80 = (await sess.execute(select(PaperPosition).where(
            PaperPosition.strategy == "signal_80", PaperPosition.token_address == "0xtax"))).scalar_one()
        assert abs(_value(p80, 1.0, s) - size / (1 + slip / 100) * (1 - slip / 100)) < 1e-9
        return True

    assert _db(body)


def test_w8zk_copies_only_that_wallets_first_buys():
    from app.paper import W8ZK

    s = _settings()

    async def body(sess):
        await process_entries(sess, s)
        await sess.commit()
        first = _trade(1, W8ZK, mint=MINT)
        first.first_buy = True
        other = _trade(2, OTHER, mint="Mint3")
        other.first_buy = True
        sess.add_all([first, other])
        await sess.commit()
        await process_entries(sess, s)
        await sess.commit()
        rows = (await sess.execute(select(PaperPosition).where(PaperPosition.strategy.like("w8zk%")))).scalars().all()
        assert {(r.token_address, r.strategy) for r in rows} == {(MINT, "w8zk_mirror"), (MINT, "w8zk_live")}
        return True

    assert _db(body)


def test_signal_eth_liq100_only_takes_deep_pools():
    s = _settings()

    async def body(sess):
        deep = Token(chain=Chain.ethereum, address="0xdeep", symbol="DEEP", liquidity_usd=150_000.0)
        thin = Token(chain=Chain.ethereum, address="0xthin", symbol="THIN", liquidity_usd=15_000.0)
        sess.add_all([deep, thin])
        await sess.flush()
        await process_entries(sess, s)                 # cursors
        await sess.commit()
        for t in (deep, thin):
            sess.add(Signal(token_id=t.id, score=85, badge=Badge.strong_alpha, price_usd=1.0, payload={}))
        await sess.commit()
        await process_entries(sess, s)
        await sess.commit()
        rows = (await sess.execute(select(PaperPosition).where(
            PaperPosition.strategy.in_(["signal_eth", "signal_eth_liq100"])))).scalars().all()
        assert {(r.token_address, r.strategy) for r in rows} == {
            ("0xdeep", "signal_eth"), ("0xthin", "signal_eth"), ("0xdeep", "signal_eth_liq100")}
        return True

    assert _db(body)


def test_signal_eth_rt_skips_coins_that_cannot_be_sold_back(monkeypatch):
    from app import eth_quotes

    losses = {"0xgood": 0.8, "0xbad": 60.0, "0xnone": None}

    async def fake(token, usd):
        return losses[token]
    monkeypatch.setattr(eth_quotes, "roundtrip_loss_pct", fake)
    s = _settings(paper_eth_quotes=True)

    async def body(sess):
        toks = [Token(chain=Chain.ethereum, address=a, symbol=a[2:].upper()) for a in losses]
        sess.add_all(toks)
        await sess.flush()
        await process_entries(sess, s)                 # cursors
        await sess.commit()
        for t in toks:
            sess.add(Signal(token_id=t.id, score=85, badge=Badge.strong_alpha, price_usd=1.0, payload={}))
        await sess.commit()
        await process_entries(sess, s)
        await sess.commit()
        rows = (await sess.execute(select(PaperPosition).where(PaperPosition.strategy == "signal_eth_rt"))).scalars().all()
        assert [r.token_address for r in rows] == ["0xgood"] and "rt 0.8%" in rows[0].trigger
        return True

    assert _db(body)


def test_signal_eth_rt_safe_also_skips_coins_whose_creator_can_take_them(monkeypatch):
    from app import eth_quotes, paper

    async def fake_rt(token, usd):
        return 1.0
    checked = []

    async def fake_take(session, tok, s):
        checked.append(tok.address)
        return "its creator 0xbad can take holders' coins" if tok.address == "0xdrain" else None
    monkeypatch.setattr(eth_quotes, "roundtrip_loss_pct", fake_rt)
    monkeypatch.setattr(paper, "_takeable", fake_take)
    s = _settings(paper_eth_quotes=True)

    async def body(sess):
        toks = [Token(chain=Chain.ethereum, address=a, symbol=a[2:].upper()) for a in ("0xclean", "0xdrain")]
        sess.add_all(toks)
        await sess.flush()
        await process_entries(sess, s)                 # cursors
        await sess.commit()
        for t in toks:
            sess.add(Signal(token_id=t.id, score=85, badge=Badge.strong_alpha, price_usd=1.0, payload={}))
        await sess.commit()
        await process_entries(sess, s)
        await sess.commit()
        rows = (await sess.execute(select(PaperPosition).where(
            PaperPosition.strategy.in_(["signal_eth_rt", "signal_eth_rt_safe"])))).scalars().all()
        return {(r.token_address, r.strategy) for r in rows}

    got = _db(body)
    assert got == {("0xclean", "signal_eth_rt"), ("0xdrain", "signal_eth_rt"), ("0xclean", "signal_eth_rt_safe")}
    assert sorted(checked) == ["0xclean", "0xdrain"]                # once per signal


def test_signal_80_noinsider_skips_coins_held_by_insider_networks(monkeypatch):
    from app import paper

    held = {"CLEANmint": 3.0, "BUNDLEmint": 42.0, "NODATAmint": None}
    asked = []

    async def fake(mint, s):
        asked.append(mint)
        return held[mint]
    monkeypatch.setattr(paper, "_insider_pct", fake)
    s = _settings()

    async def body(sess):
        toks = [Token(chain=Chain.solana, address=a, symbol=a[:4]) for a in held]
        toks.append(Token(chain=Chain.ethereum, address="0xeth", symbol="ETHC"))
        sess.add_all(toks)
        await sess.flush()
        await process_entries(sess, s)                 # cursors
        await sess.commit()
        for t in toks:
            sess.add(Signal(token_id=t.id, score=85, badge=Badge.strong_alpha, price_usd=1.0, payload={}))
        await sess.commit()
        await process_entries(sess, s)
        await sess.commit()
        rows = (await sess.execute(select(PaperPosition).where(
            PaperPosition.strategy == "signal_80_noinsider"))).scalars().all()
        return [(r.token_address, r.trigger) for r in rows]

    got = _db(body)
    assert [a for a, _ in got] == ["CLEANmint"] and "insiders 3.0%" in got[0][1]
    assert sorted(asked) == sorted(held)                       # Solana only, once per signal


def test_roundtrip_loss_from_kyber_quotes():
    import asyncio

    import httpx
    import respx

    from app import eth_quotes

    eth_quotes._cache.clear()
    eth_quotes._eth_usd = (0.0, 0.0)

    def route(req):
        q = dict(req.url.params)
        if q["tokenOut"].startswith("0xdAC17"):                                   # ETH price probe: 0.01 ETH = $20
            return httpx.Response(200, json={"data": {"routeSummary": {"amountInUsd": "20", "amountOut": "1"}}})
        if q["tokenIn"] == eth_quotes.NATIVE:                                      # buy: tokens out
            return httpx.Response(200, json={"data": {"routeSummary": {"amountOut": "5000", "gasUsd": "0.5"}}})
        wei = int(100 / 2000 * 1e18)                                               # sell: 70% of the ETH back
        return httpx.Response(200, json={"data": {"routeSummary": {"amountOut": str(int(wei * 0.7)), "gasUsd": "0.5"}}})

    async def go():
        with respx.mock:
            respx.get(eth_quotes.KYBER).mock(side_effect=route)
            return await eth_quotes.roundtrip_loss_pct("0xcoin", 100.0)

    assert asyncio.run(go()) == 31.0                          # 30% lost in the pools + $1 gas on $100


def test_take_profit_copies_exit_at_target_or_on_the_leaders_first_sell():
    s = _settings()

    async def body(sess):
        await process_entries(sess, s)
        await sess.commit()
        sess.add(_trade(1, LEADER, price=1.0))
        sess.add(_trade(2, LEADER, price=1.0, mint="Two1111"))
        await sess.commit()
        await process_entries(sess, s)
        await sess.commit()
        q = select(PaperPosition).where(PaperPosition.strategy.in_(("dulx_tp25", "dulx_tp30")))
        assert len((await sess.execute(q)).scalars().all()) == 4

        await process_exits(sess, _prices({MINT: 1.27, "Two1111": 0.5}), s)     # +27%: only tp25; -50%: no stop
        await sess.commit()
        rows = {(r.strategy, r.token_address): r for r in (await sess.execute(q)).scalars().all()}
        assert rows[("dulx_tp25", MINT)].exit_reason == "take_profit"
        assert rows[("dulx_tp30", MINT)].status == "open" and rows[("dulx_tp30", "Two1111")].status == "open"

        sess.add(_trade(3, LEADER, side="sell", price=1.1, pct_sold=20.0, remaining=8, mint=MINT))  # a trim
        await sess.commit()
        await process_exits(sess, _prices({MINT: 1.1, "Two1111": 0.5}), s)
        await sess.commit()
        for r in rows.values():
            await sess.refresh(r)
        assert rows[("dulx_tp30", MINT)].exit_reason == "leader_sold"                # its first sell: all out
        assert rows[("dulx_tp30", "Two1111")].status == "open"
        return True

    assert _db(body)


def test_frt8_first_buys_open_both_copies():
    from app.paper import WFRT8
    s = _settings()

    async def body(sess):
        await process_entries(sess, s)
        await sess.commit()
        t = _trade(1, WFRT8)
        t.first_buy = True
        sess.add(t)
        await sess.commit()
        await process_entries(sess, s)
        await sess.commit()
        rows = (await sess.execute(select(PaperPosition).where(PaperPosition.strategy.like("wfrt8%")))).scalars().all()
        assert {r.strategy for r in rows} == {"wfrt8_mirror", "wfrt8_live"}
        return True

    assert _db(body)


def test_ethereum_trade_whose_price_stops_is_a_loss_when_the_market_is_gone(monkeypatch):
    from app import eth_quotes

    answers = {"0xgone": False, "0xunknown": None}

    async def fake_market(token, usd=20.0):
        return answers[token]
    monkeypatch.setattr(eth_quotes, "has_market", fake_market)
    s = _settings(paper_eth_quotes=True)
    old = datetime.now(timezone.utc) - timedelta(minutes=s.paper_no_price_minutes + 5)

    async def body(sess):
        for addr in answers:
            sess.add(PaperPosition(strategy="signal_eth", chain=Chain.ethereum, token_address=addr, symbol=addr,
                                   status="open", size_usd=100.0, entry_time=old, entry_price=1.0, fill_price=1.015,
                                   tp_pct=50.0, sl_pct=-25.0, max_hold_minutes=360, last_price=1.12,
                                   last_priced_at=old, peak_pct=12.0, trough_pct=0.0))
        await sess.commit()
        await process_exits(sess, _prices({}), s)
        await sess.commit()
        return {p.token_address: p for p in (await sess.execute(select(PaperPosition))).scalars().all()}

    rows = _db(body)
    assert rows["0xgone"].exit_reason == "no_market" and rows["0xgone"].pnl_pct <= -100
    assert rows["0xunknown"].exit_reason == "no_price" and rows["0xunknown"].pnl_pct > 0     # unknown: last price
