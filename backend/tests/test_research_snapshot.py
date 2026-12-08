"""Research snapshot for the dashboard: built on the research side (read-only), written to a file, served by the
production API from that file. The production API never connects to the research database."""

from __future__ import annotations

import ast
import asyncio
import json
import os
import time
from datetime import timedelta
from pathlib import Path

from app.config import get_settings
from app.intel import snapshot as SN
from tests.intel_helpers import T0

ROOT = Path(__file__).resolve().parents[2]


def _row(arm: str, i: int, status: str = "filled", **kw):
    return {"arm": arm, "event_id": i, "token": f"T{i:03d}" + "x" * 40, "signal_time": f"2026-12-07T{i % 24:02d}:00:00",
            "status": status, "reason": kw.pop("reason", "take_profit"), "open": kw.pop("open", False), **kw}


def test_trim_counts_skipped_signals_newest_first_and_caps_rows_and_curves():
    rep = {"rules": {"big": 1}, "arms": {"A_v1": {"equity_curve": [(str(i), float(i)) for i in range(1000)]}},
           "trades": {"A_v1": [_row("A_v1", i) for i in range(250)] + [_row("A_v1", 900, "skipped")] * 3,
                      "B_v2": [_row("B_v2", 1, "failed", reason="entry_tx_failed")]}}
    out = SN.trim(rep)
    assert "rules" not in out
    assert out["skipped_signals"] == {"A_v1": 3, "B_v2": 0}
    assert len(out["trades"]["A_v1"]) == SN.MAX_TRADES_PER_ARM
    assert all(r["status"] != "skipped" for r in out["trades"]["A_v1"])
    times = [r["signal_time"] for r in out["trades"]["A_v1"]]
    assert times == sorted(times, reverse=True)
    curve = out["arms"]["A_v1"]["equity_curve"]
    assert len(curve) == SN.MAX_EQUITY_POINTS and curve[0] == ("0", 0.0) and curve[-1] == ("999", 999.0)
    assert out["trades"]["B_v2"][0]["reason"] == "entry_tx_failed"     # failed entries stay listed
    assert len(rep["trades"]["A_v1"]) == 253                            # the input is not modified


def test_snapshot_cannot_reach_trading_code():
    mods = set()
    for node in ast.walk(ast.parse(Path(SN.__file__).read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
        elif isinstance(node, ast.Import):
            mods.update(a.name for a in node.names)
    banned = ("app.live", "app.orders", "app.eth_trader", "app.paper", "app.curve", "app.sniper", "app.grad",
              "solders", "solana", "web3", "httpx")
    assert not [m for m in mods if any(m == b or m.startswith(b + ".") for b in banned)]


def test_build_over_the_research_database_is_read_only_and_json_serialisable():
    from sqlalchemy import func, select

    from app.intel.alpha import engine as AE
    from app.intel.alpha.models import Av2Evaluation
    from app.intel.models import SignalEvent
    from tests.intel_helpers import run_db
    from tests.test_alpha_v2_engine import seed, settings

    async def body(sf):
        await seed(sf)
        await AE.AlphaEngine(settings(), sf).run_once(now=T0 + timedelta(seconds=30))
        async with sf() as s:
            before = [(await s.execute(select(func.count()).select_from(m))).scalar() for m in (SignalEvent, Av2Evaluation)]
            out = await SN.build(s, T0 + timedelta(minutes=15), days=1, profile="balanced_v2", revision="abc1234")
            after = [(await s.execute(select(func.count()).select_from(m))).scalar() for m in (SignalEvent, Av2Evaluation)]
        return out, before, after

    out, before, after = run_db(body)
    assert before == after
    assert out["schema"] == SN.SCHEMA and out["revision"] == "abc1234" and out["simulated"] is True
    assert sum(out["alpha_v2_decisions_24h"].values()) == before[1]
    assert set(out["paper"]["arms"]) >= {"A_v1", "B_v2"} and "skipped_signals" in out["paper"]
    json.loads(json.dumps(out, default=str))


# ---- the production API serves the file, never the research database --------------------------------------------
def _serve(tmp_path, monkeypatch, content: str | bytes | None, *, age_s: float = 0.0):
    from app.api import research

    p = tmp_path / "research.json"
    if content is not None:
        p.write_bytes(content.encode() if isinstance(content, str) else content)
        t = time.time() - age_s
        os.utime(p, (t, t))
    monkeypatch.setenv("RESEARCH_SNAPSHOT_PATH", str(p))
    get_settings.cache_clear()
    try:
        return asyncio.run(research.research_snapshot())
    finally:
        get_settings.cache_clear()


def test_endpoint_serves_the_snapshot_with_its_age(tmp_path, monkeypatch):
    out = _serve(tmp_path, monkeypatch, json.dumps({"schema": 1, "paper": {"verdict": "x"}}), age_s=120)
    assert out["available"] is True and out["stale"] is False and 110 <= out["age_s"] <= 200
    assert out["snapshot"]["paper"]["verdict"] == "x"


def test_endpoint_marks_an_old_snapshot_stale(tmp_path, monkeypatch):
    out = _serve(tmp_path, monkeypatch, "{}", age_s=2 * 3600)
    assert out["available"] is True and out["stale"] is True


def test_endpoint_without_a_snapshot_or_with_a_broken_one_says_so(tmp_path, monkeypatch):
    assert _serve(tmp_path, monkeypatch, None)["available"] is False
    bad = _serve(tmp_path, monkeypatch, "{not json")
    assert bad["available"] is False and "unreadable" in bad["reason"]


def test_endpoint_refuses_an_oversized_file(tmp_path, monkeypatch):
    from app.api import research

    monkeypatch.setattr(research, "SNAPSHOT_MAX_BYTES", 10)
    out = _serve(tmp_path, monkeypatch, json.dumps({"x": "y" * 50}))
    assert out["available"] is False and "too large" in out["reason"]


def test_endpoint_is_admin_only_and_the_api_mounts_the_snapshot_read_only():
    import yaml

    from app.api.research import router

    assert any(getattr(r, "path", "") == "/api/research/snapshot" for r in router.routes)
    assert any("check_password" in repr(d.dependency) for d in router.dependencies)
    api = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]["api"]
    mounts = [v for v in api["volumes"] if "/srv/research-snapshot" in v]
    assert len(mounts) == 1 and mounts[0].endswith(":ro")
    assert "research" not in " ".join(api.get("networks") or [])     # no route to the research network


def test_research_host_writes_the_snapshot_atomically_on_a_timer():
    sh = (ROOT / "deploy/research/research_snapshot.sh").read_text(encoding="utf-8")
    assert "app.intel.cli snapshot" in sh and "set -eu" in sh
    assert sh.index("json.load") < sh.index('mv "$OUT/research.json.tmp" "$OUT/research.json"')
    timer = (ROOT / "deploy/research/sirb-research-snapshot.timer").read_text(encoding="utf-8")
    assert "OnCalendar=" in timer
    svc = (ROOT / "deploy/research/sirb-research-snapshot.service").read_text(encoding="utf-8")
    assert "research_snapshot.sh" in svc and "Nice=10" in svc
