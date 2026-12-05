"""Every change of a buy pause is in the audit log: who, when, before, after and from where (dashboard, the
accounts page, a user's own /me page, an admin blocking a user, Telegram). No secrets in the rows."""

from __future__ import annotations

import asyncio
import tempfile
import uuid

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import get_settings
from app.db import SessionLocal
from app.live import audit_account_pause, is_paused, set_paused
from app.main import app
from app.models import AuditLog, Base
from app.telegram_alerts import TelegramAlerts


def _db(body):
    async def go():
        tmp = tempfile.mkdtemp()
        eng = create_async_engine(f"sqlite+aiosqlite:///{tmp}/a.db".replace("\\", "/"))
        async with eng.begin() as c:
            await c.run_sync(Base.metadata.create_all)
        try:
            async with async_sessionmaker(eng, expire_on_commit=False)() as s:
                return await body(s)
        finally:
            await eng.dispose()
    return asyncio.run(go())


async def _rows(action: str) -> list[AuditLog]:
    async with SessionLocal() as s:
        return list((await s.execute(select(AuditLog).where(AuditLog.action == action)
                                     .order_by(AuditLog.id))).scalars())


def test_set_paused_records_before_after_and_source():
    async def body(s):
        assert await set_paused(s, True, actor="user:1", source="dashboard", ip="198.51.100.7") is False
        assert await set_paused(s, True, actor="user:1", source="dashboard") is True     # a repeat press: recorded
        assert await set_paused(s, False, actor="telegram:42", source="telegram") is True
        await s.commit()
        rows = list((await s.execute(select(AuditLog).order_by(AuditLog.id))).scalars())
        return rows, await is_paused(s)

    rows, paused = _db(body)
    assert paused is False
    assert [(r.actor, r.action, r.target, r.details, r.ip) for r in rows] == [
        ("user:1", "pause_global", "live", {"before": False, "after": True, "source": "dashboard"}, "198.51.100.7"),
        ("user:1", "pause_global", "live", {"before": True, "after": True, "source": "dashboard"}, ""),
        ("telegram:42", "pause_global", "live", {"before": True, "after": False, "source": "telegram"}, ""),
    ]
    assert all(r.at is not None for r in rows)


def test_default_caller_is_still_recorded():
    async def body(s):
        await set_paused(s, True)
        await s.commit()
        return (await s.execute(select(AuditLog))).scalars().one()

    r = _db(body)
    assert (r.actor, r.details["source"]) == ("system", "internal")


def test_account_pause_only_writes_on_a_change():
    async def body(s):
        await audit_account_pause(s, "acc", False, False, actor="admin", source="x")
        await audit_account_pause(s, "acc", True, None, actor="admin", source="x")       # field not sent
        await audit_account_pause(s, "acc", None, True, actor="admin", source="x")
        await s.commit()
        return list((await s.execute(select(AuditLog))).scalars())

    rows = _db(body)
    assert [(r.target, r.details) for r in rows] == [("acc", {"before": False, "after": True, "source": "x"})]


def test_dashboard_pause_switch_and_account_pause_are_audited(monkeypatch):
    from app.api import live as live_api

    s = get_settings()
    live_api._fails.clear()
    monkeypatch.setattr(s, "live_dashboard_password", "pw-audit")
    monkeypatch.setattr(s, "live_key_encryption_key", Fernet.generate_key().decode())
    h = {"X-Live-Password": "pw-audit"}
    with TestClient(app) as c:
        # start from a known state: other tests share the global flag
        assert c.post("/api/live/pause", json={"paused": False}, headers=h).status_code == 200
        before = len(asyncio.run(_rows("pause_global")))
        assert c.post("/api/live/pause", json={"paused": True}, headers=h).status_code == 200
        assert c.post("/api/live/pause", json={"paused": False}, headers=h).status_code == 200
        rows = asyncio.run(_rows("pause_global"))[before:]
        assert [(r.actor, r.details) for r in rows] == [
            ("admin", {"before": False, "after": True, "source": "dashboard"}),
            ("admin", {"before": True, "after": False, "source": "dashboard"})]
        assert all(r.ip for r in rows)
        name = f"audacct{uuid.uuid4().hex[:8]}"     # the app database can outlive one run locally
        new = {"name": name, "size_usd": 25, "max_open_usd": 200, "max_daily_loss_usd": 80,
               "leaders": [{"wallet": "BCyNgSB1njYWrjHubBc56UXqDqzc4ixk8UHPhGbTQ5aQ"}]}
        r = c.post("/api/live/accounts", json=new, headers=h)
        assert r.status_code == 200, r.text
        secret = r.json()["secret"]
        n0 = len(asyncio.run(_rows("pause_account")))
        assert c.patch(f"/api/live/accounts/{name}", headers=h, json={"paused": True}).status_code == 200
        assert c.patch(f"/api/live/accounts/{name}", headers=h, json={"paused": True}).status_code == 200   # no change
        assert c.patch(f"/api/live/accounts/{name}", headers=h, json={"paused": False}).status_code == 200
        rows = asyncio.run(_rows("pause_account"))[n0:]
        assert [(r.target, r.details) for r in rows] == [
            (name, {"before": False, "after": True, "source": "dashboard:accounts"}),
            (name, {"before": True, "after": False, "source": "dashboard:accounts"})]
        assert secret not in str([r.details for r in rows])
    live_api._fails.clear()


def test_telegram_live_off_and_on_are_audited():
    owner = "4242"
    bot = TelegramAlerts(get_settings().model_copy(update={"telegram_bot_token": "123:test", "telegram_chat_id": owner}))
    with TestClient(app) as c:
        try:
            before = len(asyncio.run(_rows("pause_global")))
            assert "Only the bot owner" in c.portal.call(bot.handle_command, "/live off", "999")
            assert "paused" in c.portal.call(bot.handle_command, "/live off", owner)
            assert "resumed" in c.portal.call(bot.handle_command, "/live on", owner)
            rows = asyncio.run(_rows("pause_global"))[before:]
        finally:
            c.portal.call(bot.close)
    assert [(r.actor, r.details["after"], r.details["source"]) for r in rows] == [
        (f"telegram:{owner}", True, "telegram"), (f"telegram:{owner}", False, "telegram")]
