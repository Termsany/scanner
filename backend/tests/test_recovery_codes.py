"""Two-step recovery codes (app.recovery): single use, hashes only, shown once, atomic, regeneration guarded,
rate limited and audited; account recovery when the authenticator is lost.

No network: tell_admin is silenced; throwaway SQLite databases.
"""

import asyncio
import os
import re
import tempfile

_tmp = tempfile.mkdtemp()
os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{_tmp}/rc.db".replace("\\", "/"))
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("LLM_API_KEY", "")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "")
os.environ.setdefault("SMART_ACTIVITY_CHECK_ENABLED", "false")

import pytest  # noqa: E402
from cryptography.fernet import Fernet  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select, update  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from app import recovery  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AuditLog, Base, RecoveryCode, User, UserSession  # noqa: E402
from tests.test_users import _approved, _code  # noqa: E402

PW = "a-long-password"
CODE_RE = re.compile(r"^[A-HJ-NP-Z2-9]{4}(-[A-HJ-NP-Z2-9]{4}){3}$")


@pytest.fixture()
def env(monkeypatch):
    from app import users
    from app.api import live as live_api
    from app.api import me as me_api

    async def quiet(text):
        pass

    s = get_settings()
    monkeypatch.setattr(s, "live_dashboard_password", "admin-pass-123")
    monkeypatch.setattr(s, "auth_cookie_secure", False)
    monkeypatch.setattr(s, "live_key_encryption_key", Fernet.generate_key().decode())
    monkeypatch.setattr(s, "users_enabled", True)
    monkeypatch.setattr(s, "users_registration_open", True)
    monkeypatch.setattr(me_api, "tell_admin", quiet)
    users._fails.clear()
    live_api._fails.clear()
    yield s
    users._fails.clear()
    live_api._fails.clear()
    # the test modules share one database, and other modules sign in with the shared admin password, which works
    # only while no admin exists: demote this module's admins again
    with TestClient(app) as c:
        _db(c, lambda db: db.execute(update(User).where(User.email.like("rc-%")).values(role="user")))


def _db(c, fn):
    """Run `fn(session)` on the app's own database, in the app's event loop."""
    from app.db import SessionLocal

    async def go():
        async with SessionLocal() as s:
            out = await fn(s)
            await s.commit()
            return out
    return c.portal.call(go)


def _fresh_step(c, uid):
    """Let the next authenticator code (current step) be accepted again: tests need more codes than 30 s give."""
    _db(c, lambda s: s.execute(update(User).where(User.id == uid).values(totp_last_step=None)))


def _admin_with_2fa(c, email):
    """An approved user made admin, with two-step codes on; the client holds a second-factor session."""
    uid = _approved(c, email)
    _db(c, lambda s: s.execute(update(User).where(User.id == uid).values(role="admin")))
    secret = c.post("/api/me/2fa/setup", json={"password": PW}).json()["secret"]
    assert c.post("/api/me/2fa/enable", json={"code": _code(secret)}).status_code == 200
    _fresh_step(c, uid)
    return uid, secret


def _new_codes(c, uid, secret):
    _fresh_step(c, uid)
    r = c.post("/api/me/recovery-codes", json={"password": PW, "code": _code(secret)})
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    return r.json()["codes"]


def _login(c, email, **kw):
    c.post("/api/me/logout")
    return c.post("/api/me/login", json={"email": email, "password": PW, **kw})


# ---- generation -----------------------------------------------------------------------------------------------
def test_codes_are_random_well_formed_and_unique():
    codes = [recovery.new_code() for _ in range(2000)]
    assert all(CODE_RE.fullmatch(x) for x in codes)
    assert len(set(codes)) == len(codes)
    assert recovery.normalize(codes[0].lower().replace("-", " ")) == codes[0].replace("-", "")
    assert recovery.normalize("ABCD-EFGH-1234-5678") is None          # 1 is not in the alphabet
    assert recovery.normalize("short") is None and recovery.code_hash(1, "") is None
    assert recovery.code_hash(1, codes[0]) != recovery.code_hash(2, codes[0])   # bound to the account


def test_codes_are_shown_once_and_only_hashes_are_stored(env):
    with TestClient(app) as c:
        uid, secret = _admin_with_2fa(c, "rc-store@example.com")
        codes = _new_codes(c, uid, secret)
        assert len(codes) == env.recovery_code_count and len(set(codes)) == len(codes)
        assert all(CODE_RE.fullmatch(x) for x in codes)
        st = c.get("/api/me/recovery-codes").json()
        assert st["remaining"] == st["total"] == len(codes) and "codes" not in st

        stored = _db(c, lambda s: _all(s, select(RecoveryCode.code_hash).where(RecoveryCode.user_id == uid)))
        assert len(stored) == len(codes)
        assert all(re.fullmatch(r"[0-9a-f]{64}", h) for h in stored)
        plain = {x.replace("-", "") for x in codes} | set(codes)
        assert not plain & set(stored)
        audit = _db(c, lambda s: _all(s, select(AuditLog).where(AuditLog.actor == f"user:{uid}")))
        dump = " ".join(f"{a.action} {a.target} {a.details}" for a in audit)
        assert "recovery_codes_generated" in dump and not any(x in dump for x in plain)


async def _all(s, stmt):
    return list((await s.execute(stmt)).scalars().all())


# ---- regeneration guard ---------------------------------------------------------------------------------------
def test_new_codes_need_two_step_codes_recent_mfa_password_and_a_fresh_code(env):
    with TestClient(app) as c:
        uid = _approved(c, "rc-guard-plain@example.com")
        r = c.post("/api/me/recovery-codes", json={"password": PW, "code": "000000"})
        assert r.status_code == 403                                      # no two-step codes
        c.post("/api/me/logout")

        uid, secret = _admin_with_2fa(c, "rc-guard@example.com")
        assert c.post("/api/me/recovery-codes", json={"password": "wrong-password", "code": _code(secret)}
                      ).status_code == 401
        assert c.post("/api/me/recovery-codes", json={"password": PW, "code": "123456"}).status_code == 401
        old = _new_codes(c, uid, secret)

        # a session without a second factor (e.g. a non-MFA sign-in) cannot make codes
        _db(c, lambda s: s.execute(update(UserSession).where(UserSession.user_id == uid).values(mfa=False)))
        _fresh_step(c, uid)
        r = c.post("/api/me/recovery-codes", json={"password": PW, "code": _code(secret)})
        assert r.status_code == 403 and "sign in again" in r.json()["detail"].lower()

        # a second-factor session that is not recent cannot either
        from datetime import datetime, timedelta, timezone

        long_ago = datetime.now(timezone.utc) - timedelta(minutes=env.recovery_recent_auth_minutes + 1)
        _db(c, lambda s: s.execute(update(UserSession).where(UserSession.user_id == uid)
                                   .values(mfa=True, created_at=long_ago)))
        assert c.post("/api/me/recovery-codes", json={"password": PW, "code": _code(secret)}).status_code == 403

        # a recovery code is not a second factor for making recovery codes
        _db(c, lambda s: s.execute(update(UserSession).where(UserSession.user_id == uid)
                                   .values(created_at=datetime.now(timezone.utc))))
        assert c.post("/api/me/recovery-codes", json={"password": PW, "code": old[0]}).status_code == 401
        actions = _db(c, lambda s: _all(s, select(AuditLog.action).where(AuditLog.actor == f"user:{uid}")))
        assert actions.count("recovery_codes_refused") == 2


def test_new_set_invalidates_every_old_code(env):
    with TestClient(app) as c:
        email = "rc-regen@example.com"
        uid, secret = _admin_with_2fa(c, email)
        first = _new_codes(c, uid, secret)
        second = _new_codes(c, uid, secret)
        assert not set(first) & set(second)
        assert c.get("/api/me/recovery-codes").json()["remaining"] == len(second)
        for old in first[:3]:
            assert _login(c, email, recovery_code=old).status_code == 401
        assert _login(c, email, recovery_code=second[0]).status_code == 200


# ---- sign-in with a recovery code -----------------------------------------------------------------------------
def test_recovery_code_signs_an_admin_in_once_and_replay_fails(env):
    with TestClient(app) as c:
        email = "rc-login@example.com"
        uid, secret = _admin_with_2fa(c, email)
        codes = _new_codes(c, uid, secret)

        assert _login(c, email).status_code == 401                         # still needs a second factor
        r = _login(c, email, recovery_code=codes[0].lower().replace("-", ""))  # forgiving about case and dashes
        assert r.status_code == 200 and r.json()["recovery_codes_left"] == len(codes) - 1
        me = c.get("/api/live/admin/me").json()
        assert me["mfa_session"] is True                                   # counts as the second factor

        assert _login(c, email, recovery_code=codes[0]).status_code == 401   # replay
        assert _login(c, email, recovery_code="AAAA-BBBB-CCCC-DDDD").status_code == 401
        assert _login(c, email, recovery_code=codes[1], password="wrong-password").status_code == 401
        st = _db(c, lambda s: recovery.status(s, uid))
        assert st["remaining"] == len(codes) - 1                           # a wrong password spends nothing

        used = _db(c, lambda s: _all(s, select(RecoveryCode).where(RecoveryCode.user_id == uid,
                                                                    RecoveryCode.used_at.is_not(None))))
        assert len(used) == 1 and used[0].used_ip
        actions = _db(c, lambda s: _all(s, select(AuditLog.action).where(AuditLog.actor == f"user:{uid}")))
        assert actions.count("recovery_code_used") == 1 and actions.count("recovery_code_failed") == 2


def test_wrong_recovery_codes_are_rate_limited(env):
    with TestClient(app) as c:
        email = "rc-limit@example.com"
        uid, secret = _admin_with_2fa(c, email)
        codes = _new_codes(c, uid, secret)
        statuses = []
        for i in range(10):
            statuses.append(_login(c, email, recovery_code=f"AAAA-BBBB-CCCC-{'DEFG'[i % 4] * 4}").status_code)
        assert 429 in statuses
        assert _login(c, email, recovery_code=codes[0]).status_code == 429   # even a good code waits
        assert _db(c, lambda s: recovery.status(s, uid))["remaining"] == len(codes)


# ---- atomic consumption ---------------------------------------------------------------------------------------
def test_concurrent_use_of_one_code_lets_exactly_one_through():
    async def go():
        tmp = tempfile.mkdtemp()
        eng = create_async_engine(f"sqlite+aiosqlite:///{tmp}/race.db".replace("\\", "/"),
                                  connect_args={"timeout": 30})
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        mk = async_sessionmaker(eng, expire_on_commit=False)
        try:
            async with mk() as s:
                codes = await recovery.replace_codes(s, 7, 3)
                await s.commit()

            async def attempt(code):
                async with mk() as s:
                    return await recovery.consume(s, 7, code, "198.51.100.1")

            wins = await asyncio.gather(*[attempt(codes[0]) for _ in range(12)])
            other = await asyncio.gather(attempt(codes[1]), attempt(codes[1].lower()))
            async with mk() as s:
                st = await recovery.status(s, 7)
                wrong_user = await recovery.consume(s, 8, codes[2])
            return wins, other, st, wrong_user
        finally:
            await eng.dispose()

    wins, other, st, wrong_user = asyncio.run(go())
    assert wins.count(True) == 1
    assert other.count(True) == 1
    assert st["remaining"] == 1 and st["total"] == 3
    assert wrong_user is False                                         # a code only works for its own account


# ---- account recovery -----------------------------------------------------------------------------------------
def test_lost_phone_recovery_end_to_end(env):
    with TestClient(app) as c:
        email = "rc-recover@example.com"
        uid, secret = _admin_with_2fa(c, email)
        codes = _new_codes(c, uid, secret)

        # phone lost: sign in with a recovery code, then turn the old authenticator off with another one
        assert _login(c, email, recovery_code=codes[0]).status_code == 200
        assert c.post("/api/me/2fa/disable", json={"password": PW, "recovery_code": codes[0]}).status_code == 401
        r = c.post("/api/me/2fa/disable", json={"password": PW, "recovery_code": codes[1]})
        assert r.status_code == 200, r.text
        u = _db(c, lambda s: s.get(User, uid))
        assert not u.totp_enabled and u.withdraw_locked_until is not None   # withdrawals wait, as for any reset
        assert _db(c, lambda s: recovery.status(s, uid))["total"] == 0      # the old set is gone with it
        assert c.get("/api/live/admin/me").json()["mfa_required"] is True   # admin pages wait for a new authenticator

        # a new authenticator and a new set
        secret2 = c.post("/api/me/2fa/setup", json={"password": PW}).json()["secret"]
        assert c.post("/api/me/2fa/enable", json={"code": _code(secret2)}).status_code == 200
        fresh = _new_codes(c, uid, secret2)
        assert _login(c, email, recovery_code=codes[2]).status_code == 401  # nothing from the old set works
        assert _login(c, email, recovery_code=fresh[0]).status_code == 200


def test_every_two_step_reset_deletes_the_recovery_codes(env):
    with TestClient(app) as c:
        # a user with two-step codes and a set (approved while no admin exists yet)
        user_id = _approved(c, "rc-reset-user@example.com")
        secret = c.post("/api/me/2fa/setup", json={"password": PW}).json()["secret"]
        assert c.post("/api/me/2fa/enable", json={"code": _code(secret)}).status_code == 200
        _new_codes(c, user_id, secret)
        assert _db(c, lambda s: recovery.status(s, user_id))["total"] == env.recovery_code_count
        c.post("/api/me/logout")

        # an admin (second-factor session) resets that user's two-step codes from the accounts page
        admin_id, admin_secret = _admin_with_2fa(c, "rc-reset-admin@example.com")
        assert c.post(f"/api/live/users/{user_id}/reset-2fa").status_code == 200
        assert _db(c, lambda s: recovery.status(s, user_id))["total"] == 0

        # the server-shell tool for an admin who lost everything drops the admin's own set too
        _new_codes(c, admin_id, admin_secret)
        from app import admin_tools

        assert c.portal.call(admin_tools._reset_2fa, "rc-reset-admin@example.com") == 0
        assert _db(c, lambda s: recovery.status(s, admin_id))["total"] == 0
        assert not _db(c, lambda s: s.get(User, admin_id)).totp_enabled
