"""Shadow isolation: no experimental signal can reach a live executor, the paper engine or the V1 score.

Static checks on the source (who imports what, which tables are read) plus a runtime check that shadow capture
writes only intel tables."""

import ast
from pathlib import Path

from sqlalchemy import func, select

from app.intel.capture import build_records, write_capture
from app.intel.models import SignalEvent
from app.intel.shadow import SHADOW_SCORERS
from app.models import Signal
from tests.intel_helpers import run_db
from tests.test_intel_capture import _cycle

APP = Path(__file__).resolve().parents[1] / "app"
TRADING = ("live.py", "paper.py", "eth_trader.py", "sniper.py", "curve.py", "curve_live.py", "grad.py",
           "orders.py", "scoring_engine.py", "smart_money.py", "wallet_tracker.py", "performance.py",
           "telegram_alerts.py", "price_alerts.py", "api/live.py", "api/me.py", "api/tokens.py")


def _imports(path: Path) -> set[str]:
    mods: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            mods |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
    return mods


def test_trading_code_never_imports_or_reads_intel():
    for rel in TRADING:
        p = APP / rel
        src = p.read_text(encoding="utf-8")
        assert not any(m.startswith("app.intel") for m in _imports(p)), rel
        assert "intel_" not in src and "SignalEvent" not in src, rel


def test_intel_code_never_touches_executors_or_the_live_channel():
    banned = ("app.live", "app.paper", "app.eth_trader", "app.sniper", "app.orders", "app.curve_live", "app.grad",
              "app.wallet_check", "app.accounts", "app.billing")
    import re

    for p in list((APP / "intel").rglob("*.py")) + [APP / "api" / n for n in (
            "research.py", "research_sm.py", "research_early.py", "research_alpha.py")]:
        mods = _imports(p)
        assert not [m for m in mods if m.startswith(banned)], p.name
        src = p.read_text(encoding="utf-8")
        # trading executors (live.Executor, JupiterExecutor); the stdlib process pool used for research CPU is fine
        assert not re.search(r"(?<!ProcessPool)(?<!ThreadPool)Executor\b", src), (p.name, "Executor")
        for word in ("sendTransaction", "redis_signal_channel", ".publish("):
            assert word not in src, (p.name, word)
        assert not re.search(r"(?<![A-Za-z])Signal\(", src), (p.name, "Signal(")   # never a V1 signals row


def test_scanner_only_hands_over_and_only_when_enabled():
    src = (APP / "scanner_worker.py").read_text(encoding="utf-8")
    assert "if self.intel.enabled:" in src
    assert src.count("intel_scored.append") == 1
    # maybe_signal / compute_alpha_score are called exactly as before the capture was added
    assert "payload = await self.maybe_signal(session, token, m, score, sec)" in src


def test_shadow_events_are_separate_and_never_signals():
    rec = build_records(_cycle(), research_min_score=0, negative_rate=0.0, shadow=True, max_rows=100)
    shadow = [e for e in rec["events"] if e["mode"] == "shadow"]
    assert shadow and all(e["strategy_id"].startswith("shadow:") for e in shadow)
    assert {e["strategy_id"] for e in shadow} <= {s.strategy_id for s in SHADOW_SCORERS}
    assert not [e for e in rec["events"] if e["mode"] == "shadow" and e.get("legacy_signal_id")]
    off = build_records(_cycle(), research_min_score=0, negative_rate=0.0, shadow=False, max_rows=100)
    assert not [e for e in off["events"] if e["mode"] == "shadow"]

    async def body(factory):
        async with factory() as s:
            await write_capture(s, _cycle(), research_min_score=0, negative_rate=0.0, shadow=True)
            await s.commit()
            n_sig = (await s.execute(select(func.count()).select_from(Signal))).scalar()
            modes = dict((await s.execute(select(SignalEvent.mode, func.count()).group_by(SignalEvent.mode))).all())
            return n_sig, modes
    n_sig, modes = run_db(body)
    assert n_sig == 0 and modes.get("shadow", 0) >= 1


def test_a_broken_shadow_scorer_cannot_break_capture(monkeypatch):
    import app.intel.capture as cap
    from app.intel.shadow import ShadowScorer

    def boom(f, s):
        raise RuntimeError("bad experimental code")
    monkeypatch.setattr(cap, "SHADOW_SCORERS", (ShadowScorer("shadow:boom", "0", 0, boom, ""),))
    rec = build_records(_cycle(), research_min_score=0, negative_rate=0.0, shadow=True, max_rows=100)
    assert rec["observations"] and not [e for e in rec["events"] if e["mode"] == "shadow"]
