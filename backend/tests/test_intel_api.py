"""Research API: admin-only with the second factor, strict request models, backtests outside the request."""

import os
import tempfile
import time
from pathlib import Path

_tmp = tempfile.mkdtemp()
os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{_tmp}/intel_api.db".replace("\\", "/"))
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("LLM_API_KEY", "")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "")
os.environ.setdefault("SMART_ACTIVITY_CHECK_ENABLED", "false")

import asyncio  # noqa: E402

from cryptography.fernet import Fernet  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.main import app  # noqa: E402

PW = {"X-Live-Password": "research-pass-1"}
PATHS = ("/api/research/health", "/api/research/coverage", "/api/research/baseline", "/api/research/events",
         "/api/research/strategies", "/api/research/backtests", "/api/research/features",
         "/api/research/sm/overview", "/api/research/sm/wallets", "/api/research/sm/clusters",
         "/api/research/sm/copy-latency", "/api/research/sm/tokens", "/api/research/sm/validation",
         "/api/research/early/overview", "/api/research/early/tokens", "/api/research/early/manipulation",
         "/api/research/early/deployers", "/api/research/early/latency", "/api/research/early/ticks",
         "/api/research/early/validation", "/api/research/early/db",
         "/api/research/alpha/overview", "/api/research/alpha/evaluations", "/api/research/alpha/signals",
         "/api/research/alpha/compare", "/api/research/alpha/calibration",
         "/api/research/alpha/sample-size", "/api/research/alpha/ml-readiness", "/api/research/alpha/ml/compare")


def _env(monkeypatch):
    from app import users

    s = get_settings()
    monkeypatch.setattr(s, "live_dashboard_password", "research-pass-1")
    monkeypatch.setattr(s, "auth_cookie_secure", False)
    monkeypatch.setattr(s, "users_enabled", True)
    monkeypatch.setattr(s, "users_registration_open", True)
    monkeypatch.setattr(s, "live_key_encryption_key", Fernet.generate_key().decode())
    users._fails.clear()
    return s


def _drop_admins():
    async def drop():
        from sqlalchemy import delete

        from app.db import SessionLocal
        from app.models import User
        async with SessionLocal() as ses:
            await ses.execute(delete(User).where(User.role == "admin"))
            await ses.commit()
    asyncio.run(drop())


def test_research_endpoints_need_an_admin_with_a_second_factor(monkeypatch):
    from app.users import _totp

    s = _env(monkeypatch)
    assert s.admin_require_2fa is True
    try:
        with TestClient(app) as c:
            for p in PATHS:
                assert c.get(p).status_code == 401, p                     # nobody signed in
            assert c.post("/api/research/backtests", json={}).status_code == 401
            # a plain user session is not an admin
            assert c.post("/api/me/register", json={"email": "u@example.com", "password": "a-long-password"}
                          ).status_code in (200, 201)
            assert c.get("/api/research/health").status_code == 401
            c.post("/api/me/logout")
            # first setup only (no admin yet): the shared password still works, like every admin page
            assert c.get("/api/research/health", headers=PW).status_code == 200
            # an admin without two-step codes: refused (403), even with the old password header
            r = c.post("/api/live/admin/setup", json={"current_password": "research-pass-1",
                                                      "email": "res@example.com", "password": "a-new-long-pass"})
            assert r.status_code == 200
            for p in PATHS:
                assert c.get(p).status_code == 403, p
            assert c.get("/api/research/health", headers=PW).status_code == 403
            # with the second factor: allowed
            secret = c.post("/api/me/2fa/setup", json={"password": "a-new-long-pass"}).json()["secret"]
            assert c.post("/api/me/2fa/enable", json={"code": _totp(secret, int(time.time()) // 30)}).status_code == 200
            for p in PATHS:
                r = c.get(p)
                assert r.status_code == 200, (p, r.text)
                assert r.headers.get("Cache-Control") == "no-store"
            h = c.get("/api/research/health").json()
            assert h["flags"]["intel_capture_enabled"] is False and "storage_rows" in h
            ov = c.get("/api/research/sm/overview").json()
            assert ov["experimental"] is True and ov["calibrated"] is False
            assert ov["flags"]["intel_sm_enabled"] is False
            assert c.get("/api/research/sm/validation").json()["enough_data"] is False     # never invented
            ev = c.get("/api/research/early/overview").json()
            assert ev["experimental"] is True and ev["flags"]["intel_early_enabled"] is False
            assert c.get("/api/research/early/validation").json()["enough_data"] is False
            assert c.get("/api/research/early/tokens?page_size=100000").status_code == 422
            assert c.get("/api/research/early/tokens/solana/not-an-address!").status_code in (404, 422)
            assert c.get("/api/research/early/latency?hours=0").status_code == 422
            assert c.get("/api/research/sm/wallets?page_size=100000").status_code == 422
            assert c.get("/api/research/sm/wallets/solana/not-an-address!").status_code in (404, 422)
            av = c.get("/api/research/alpha/overview").json()
            assert av["experimental"] is True and av["simulated"] is True and av["calibrated"] is False
            assert av["live_execution"] is False and av["flags"]["intel_alpha_v2_enabled"] is False
            cmp_ = c.get("/api/research/alpha/compare").json()
            assert cmp_["readiness"]["descriptive_ready"] is False and cmp_["population"]["rows"] == 0
            assert c.get("/api/research/alpha/calibration").json()["ready"] is False     # never invented
            assert c.get("/api/research/alpha/ml-readiness").json()["status"] == "NOT_READY"
            ml = c.get("/api/research/alpha/ml/compare").json()
            assert ml["readiness"]["status"] == "NOT_READY" and ml["v3"]["status"] == "none"
            assert ml["development_examples"] == 0 and set(ml["arms"]) == {"v1", "v2"}
            import argparse
            import tempfile

            from app.intel.ml.__main__ import _export
            from app.intel.ml.dataset import read_jsonl
            out = Path(tempfile.mkdtemp()) / "ds.jsonl"
            ns = argparse.Namespace(out=str(out), horizon="24h", target=50, stop=20, limit=1000)
            exp = c.portal.call(_export, ns)                  # read-only export runs against the real schema
            assert exp["examples"] == 0 and exp["population_rows"] == 0 and read_jsonl(out)[0] == []
            ss = c.get("/api/research/alpha/sample-size").json()
            assert ss["observed"]["independent_tokens"] == 0 and ss["assumption_phase7"]["per_arm"] > 300
            assert c.get("/api/research/alpha/evaluations?page_size=100000").status_code == 422
            assert c.get("/api/research/alpha/evaluations?decision=BUY").status_code == 422
            assert c.get("/api/research/alpha/evaluations/0").status_code == 422
            assert c.get("/api/research/alpha/evaluations/999999").status_code == 404
            assert c.get("/api/research/alpha/evaluations/999999/reproduce").status_code == 404
            assert c.get("/api/research/alpha/tokens/solana/not-an-address!").status_code in (404, 422)
            base = c.get("/api/research/baseline").json()
            assert base["enough_data"] is False and "Not enough" in base["note"]     # never invented
    finally:
        _drop_admins()


def test_backtest_requests_are_strict_and_run_in_the_background(monkeypatch):
    _env(monkeypatch)
    _drop_admins()
    with TestClient(app) as c:
        bad = ['{"exit": {"tp_pct": NaN}}', '{"portfolio": {"size_usd": Infinity}}', '{"seed": -1}',
               '{"entry": {"strategy_ids": ["live_trader"]}}', '{"execution": {"fail_rate": 1.5}}',
               '{"strategy_id": "../../etc"}']
        for raw in bad:
            r = c.post("/api/research/backtests", content=raw,
                       headers={**PW, "Content-Type": "application/json"})
            assert r.status_code == 422, raw
        r = c.post("/api/research/backtests", json={"seed": 3}, headers=PW)
        assert r.status_code == 202, r.text
        run_id = r.json()["run_id"]
        assert r.json()["simulated"] is True
        for _ in range(100):
            got = c.get(f"/api/research/backtests/{run_id}", headers=PW).json()
            if got["status"] in ("done", "failed"):
                break
            time.sleep(0.05)
        assert got["status"] == "done", got
        assert got["metrics"]["simulated"] is True and got["seed"] == 3 and got["config_hash"]
        assert "fills" in got["assumptions"]
        # test split: refused unless final, and only once per config
        assert c.post("/api/research/backtests", json={"seed": 3, "split": "test"}, headers=PW).status_code == 409
        assert c.post("/api/research/backtests", json={"seed": 4, "split": "test", "final": True},
                      headers=PW).status_code == 202
        assert c.post("/api/research/backtests", json={"seed": 4, "split": "test", "final": True},
                      headers=PW).status_code == 409
        assert c.get("/api/research/backtests/nope", headers=PW).status_code == 404
