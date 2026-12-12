"""Ethereum trader: the daily live-vs-paper report (app/eth_report.py), its once-a-day schedule, the heartbeat, and the
watchdog's checks on it (deploy/monitor/watchdog.py)."""

import asyncio
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app import eth_report
from app.config import Settings
from app.eth_trader import EthSignalTrader
from app.models import Chain, LivePosition, PaperPosition, TrackerCursor
from tests.test_assistant import _Ctx
from tests.test_live import _db

NOW = datetime(2026, 12, 13, 7, 0, tzinfo=timezone.utc)


def _live(sym, pnl, opened, closed=True, mode="live"):
    return LivePosition(mode=mode, account="eth", token_address="0x" + sym.lower(), symbol=sym, leader_wallet="signal:eth",
                        leader_trade_id=1, status="closed" if closed else "open", cost_usd=35.0, tokens_raw="0",
                        pnl_usd=pnl, exit_reason="take_profit" if (pnl or 0) > 0 else "stop_loss",
                        opened_at=opened, closed_at=opened + timedelta(hours=1) if closed else None)


def _paper(sym, pct, entry, strategy="signal_eth_rt", status="closed"):
    return PaperPosition(strategy=strategy, chain=Chain.ethereum, token_address="0x" + sym.upper(), symbol=sym,
                         trigger="score 85", status=status, size_usd=100.0, entry_time=entry, entry_price=1.0,
                         fill_price=1.0, tp_pct=50.0, sl_pct=-25.0, max_hold_minutes=360, pnl_pct=pct,
                         pnl_usd=pct, exit_reason="take_profit" if (pct or 0) > 0 else "stop_loss")


def test_report_matches_each_trade_with_its_paper_twin():
    async def body(sess):
        t = NOW - timedelta(hours=5)
        sess.add_all([
            _live("WIN", 17.5, t), _paper("WIN", 46.0, t + timedelta(seconds=40)),            # +50% live vs +46% paper
            _paper("WIN", 10.0, t + timedelta(minutes=14), strategy="signal_eth"),               # other rule: ignored
            _live("LOSS", -10.5, t + timedelta(minutes=30)), _paper("LOSS", -31.0, t + timedelta(minutes=31)),
            _live("SOLO", -1.0, t + timedelta(hours=1)),                                       # paper didn't take it
            _paper("SOLO", 5.0, t + timedelta(hours=2)),                                       # an hour later: not it
            _live("OLD", 10.0, NOW - timedelta(days=3)),                                       # before the last 24 h
            _live("DRY", 99.0, t, mode="dry"),
            _live("OPEN", None, t, closed=False),
        ])
        await sess.commit()
        rows = await eth_report.compare(sess, "live", since=NOW - timedelta(hours=24))
        text = await eth_report.daily_report(sess, "live", NOW)
        return rows, text

    rows, text = _db(body)
    by = {r["symbol"]: r for r in rows}
    assert set(by) == {"WIN", "LOSS", "SOLO"}
    assert abs(by["WIN"]["live_pct"] - 50.0) < 1e-9 and by["WIN"]["paper_pct"] == 46.0 and abs(by["WIN"]["gap"] - 4.0) < 1e-9
    assert abs(by["LOSS"]["gap"] - 1.0) < 1e-9
    assert by["SOLO"]["paper"] is None and by["SOLO"]["gap"] is None
    assert "Last 24 h: 3 trades · +$6.00 · 1/3 won" in text
    assert "matched with paper: 2 · avg live +10.0% vs paper +7.5% (gap +2.5 pts)" in text
    assert "$SOLO: live -2.9% (−$1.00) SL · paper: no trade" in text
    assert "Since the start: 4 trades · +$16.00" in text and "4/50 trades toward the size review · 1 open now" in text
    assert "DRY" not in text


def test_report_once_a_day_from_the_hour_and_heartbeat(monkeypatch):
    from app import eth_trader

    sent = []

    async def notify(t):
        sent.append(t)

    clock = [NOW.replace(hour=5)]
    monkeypatch.setattr(eth_trader, "_now", lambda: clock[0])

    async def body(sess):
        tr = EthSignalTrader(Settings(eth_trader_mode="dry", eth_report_hour_utc=6), session_factory=lambda: _Ctx(sess),
                             notify=notify)
        early = await tr.maybe_report()                    # 05:00: too early
        clock[0] = NOW                                     # 07:00
        first, again = await tr.maybe_report(), await tr.maybe_report()
        clock[0] = NOW + timedelta(days=1)
        nextday = await tr.maybe_report()
        await tr.beat(sess)
        beat = (await sess.get(TrackerCursor, "live:heartbeat:eth")).value
        return early, first, again, nextday, beat

    early, first, again, nextday, beat = _db(body)
    assert (early, first, again, nextday) == (False, True, False, True) and len(sent) == 2
    assert sent[0].startswith("[eth dry] 📊 Daily report") and "no trades" in sent[0]
    assert beat == NOW.replace(day=14).isoformat()


def _watchdog():
    path = Path(__file__).resolve().parents[2] / "deploy" / "monitor" / "watchdog.py"
    spec = importlib.util.spec_from_file_location("watchdog_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_watchdog_flags_a_stopped_or_behind_eth_trader_and_a_low_wallet():
    wd = _watchdog()
    fresh = datetime.now(timezone.utc).isoformat()
    stale = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    assert wd.eth_problems("live", fresh, 0, "", 0.14) == {}
    bad = wd.eth_problems("live", stale, 3, stale, 0.005)
    assert set(bad) == {"beat:eth", "eth:behind", "eth:low"}
    assert "stopped (last step: 30 min ago)" in bad["beat:eth"] and "3 not looked at" in bad["eth:behind"]
    assert set(wd.eth_problems("dry", None, 0, "", None)) == {"beat:eth"}
