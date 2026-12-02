"""Security regression tests (docs/security/SECURITY_AUDIT.md). Every test names the finding it pins down.

No network and no real transaction: executors, RPCs and Redis are fakes; databases are throwaway SQLite files.
"""

import asyncio
import math
import os
import tempfile

_tmp = tempfile.mkdtemp()
os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{_tmp}/sec.db".replace("\\", "/"))
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("LLM_API_KEY", "")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "")
os.environ.setdefault("SMART_ACTIVITY_CHECK_ENABLED", "false")

import pytest  # noqa: E402
from cryptography.fernet import Fernet  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.config import Settings, get_settings  # noqa: E402
from app.main import app  # noqa: E402
from tests.test_live import FakeExec, _db, _s, _trade  # noqa: E402
from tests.test_users import ADMIN, _approved, _code  # noqa: E402

DEST = "BCyNgSB1njYWrjHubBc56UXqDqzc4ixk8UHPhGbTQ5aQ"


@pytest.fixture()
def env(monkeypatch):
    from app import users

    s = get_settings()
    monkeypatch.setattr(s, "live_dashboard_password", "admin-pass-123")
    monkeypatch.setattr(s, "auth_cookie_secure", False)
    monkeypatch.setattr(s, "live_key_encryption_key", Fernet.generate_key().decode())
    monkeypatch.setattr(s, "users_enabled", True)
    monkeypatch.setattr(s, "users_registration_open", True)
    users._fails.clear()
    yield s
    users._fails.clear()


async def _quiet(text):
    pass


def _with_2fa(c, email):
    uid = _approved(c, email)
    secret = c.post("/api/me/2fa/setup", json={"password": "a-long-password"}).json()["secret"]
    assert c.post("/api/me/2fa/enable", json={"code": _code(secret)}).status_code == 200
    return uid, secret


# ---- SEC-01: NaN / Infinity limits ------------------------------------------------------------------------
def test_sec01_nan_limits_refused_by_api_and_check_limits(env, monkeypatch):
    from app.accounts import AccountError, check_limits
    from app.api import me as me_api

    monkeypatch.setattr(me_api, "tell_admin", _quiet)
    for bad in ((10, math.nan, 5), (10, 100, math.nan), (10, math.inf, 5), (math.nan, 100, 5)):
        with pytest.raises(AccountError):
            check_limits(*bad, None, None)
    with TestClient(app) as c:
        uid = _approved(c, "nan@example.com")
        c.post(f"/api/live/accounts/u{uid}", headers=ADMIN)    # (approval already set caps to defaults)
        # Python's JSON parser accepts the bare NaN / Infinity literals: the request models must refuse them
        for raw in ('{"max_open_usd": NaN}', '{"max_daily_loss_usd": Infinity}', '{"size_usd": -Infinity}'):
            r = c.patch("/api/me/account", content=raw, headers={"Content-Type": "application/json"})
            assert r.status_code == 422, raw
        me = c.get("/api/me").json()["account"]["settings"]
        assert all(math.isfinite(me[k]) for k in ("size_usd", "max_open_usd", "max_daily_loss_usd"))


def test_sec01_engine_never_buys_with_nan_limits():
    from app.live import Account, CopyEngine

    x = FakeExec()

    async def body(sess):
        eng = CopyEngine(x, _s())
        eng.a.max_open_usd = math.nan            # however it got there: the engine fails closed
        await eng.step(sess)
        sess.add(_trade(mint="NANM"))
        await sess.commit()
        await eng.step(sess)
        return eng

    _db(body)
    assert not [c for c in x.calls if c[0] == "buy"]
    assert Account  # imported for the type only


# ---- SEC-02: central risk layer -----------------------------------------------------------------------------
def test_sec02_risk_layer_refuses_impossible_values():
    from app.risk import RiskError, check_buy, check_sell, check_transfer

    s = Settings()
    for usd in (math.nan, math.inf, 0, -5, "10", None, True):
        with pytest.raises(RiskError):
            check_buy(usd, s=s)
    with pytest.raises(RiskError):
        check_buy(s.risk_max_trade_usd + 1, s=s)
    with pytest.raises(RiskError):
        check_buy(10, max_price=math.nan, s=s)
    for bps in (0, -1, 10_000, math.nan):
        with pytest.raises(RiskError):
            check_buy(10, slippage_bps=bps, s=s)
    for raw in (0, -1, 1.5, math.nan, "5", True):
        with pytest.raises(RiskError):
            check_sell(raw)
    for lamports in (0, -1, 1.0, int(s.risk_max_withdraw_sol * 1e9) + 1):
        with pytest.raises(RiskError):
            check_transfer(lamports, s)
    check_buy(25.0, max_price=0.001, slippage_bps=1_500, s=s)
    check_sell(1)
    check_transfer(5_000, s)


def test_sec02_executor_checks_before_any_network_call():
    from app.live import JupiterExecutor
    from app.risk import RiskError

    async def go():
        x = JupiterExecutor(Settings(live_mode="dry"), live=False)
        try:
            with pytest.raises(RiskError):
                await x.buy("So11111111111111111111111111111111111111112", math.nan)
            with pytest.raises(RiskError):
                await x.sell("So11111111111111111111111111111111111111112", -1)
        finally:
            await x.close()

    asyncio.run(go())


# ---- SEC-03: two-step code replay race ------------------------------------------------------------------------
def test_sec03_totp_step_is_spent_atomically(env, monkeypatch):
    from app.api import me as me_api
    from app.db import SessionLocal
    from app.models import User
    from app.users import consume_totp_step

    monkeypatch.setattr(me_api, "tell_admin", _quiet)
    with TestClient(app) as c:
        uid, _ = _with_2fa(c, "race@example.com")

        async def go():
            async with SessionLocal() as s1, SessionLocal() as s2:
                u1, u2 = await s1.get(User, uid), await s2.get(User, uid)
                step = (u1.totp_last_step or 0) + 5
                # both sessions read the same old last_step; only one may spend the new step
                first = await consume_totp_step(s1, u1, step)
                second = await consume_totp_step(s2, u2, step)
                return first, second

        assert c.portal.call(go) == (True, False)


def test_sec03_code_is_spent_even_when_key_export_then_refuses(env, monkeypatch):
    from app.api import me as me_api

    monkeypatch.setattr(me_api, "tell_admin", _quiet)
    with TestClient(app) as c:
        _, secret = _with_2fa(c, "spent@example.com")
        code = _code(secret, 1)
        assert c.post("/api/me/account/reveal-key", json={"password": "a-long-password", "code": code}
                      ).status_code == 200
        # same code again (a second request with a captured code): refused as used, not "already shown"
        r = c.post("/api/me/account/reveal-key", json={"password": "a-long-password", "code": code})
        assert r.status_code == 401


def test_sec03_totp_enable_is_rate_limited(env, monkeypatch):
    from app.api import me as me_api

    monkeypatch.setattr(me_api, "tell_admin", _quiet)
    with TestClient(app) as c:
        _approved(c, "enable@example.com")
        secret = c.post("/api/me/2fa/setup", json={"password": "a-long-password"}).json()["secret"]
        wrong = "000000" if _code(secret) != "000000" else "111111"
        codes = [c.post("/api/me/2fa/enable", json={"code": wrong}).status_code for _ in range(9)]
        assert codes[:8] == [401] * 8 and codes[8] == 429
        assert c.post("/api/me/2fa/enable", json={"code": _code(secret)}).status_code == 429


def test_sec03_password_change_is_rate_limited(env, monkeypatch):
    from app.api import me as me_api

    monkeypatch.setattr(me_api, "tell_admin", _quiet)
    with TestClient(app) as c:
        _approved(c, "pwchange@example.com")
        codes = [c.post("/api/me/password", json={"current": "wrong-guess-123", "new": "brand-new-password"}
                        ).status_code for _ in range(9)]
        assert codes[:8] == [401] * 8 and codes[8] == 429


# ---- SEC-04: rate limiter shared and fail closed; spoofed X-Real-IP --------------------------------------------
def test_sec04_limiter_fails_closed_when_redis_is_down(env, monkeypatch):
    from app import users

    class Down:
        async def mget(self, *a):
            raise ConnectionError("redis down")

    monkeypatch.setattr(env, "redis_url", "redis://127.0.0.1:1/0")
    monkeypatch.setattr(users, "_redis_client", [Down()])
    with TestClient(app) as c:
        r = c.post("/api/me/login", json={"email": "x@example.com", "password": "whatever-password"})
        assert r.status_code == 503


def test_sec04_limiter_uses_redis_when_set(env, monkeypatch):
    from app import users

    store: dict[str, int] = {}

    class Pipe:
        def __init__(self):
            self.ops = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def incr(self, k):
            self.ops.append(k)

        def expire(self, *a, **kw):
            pass

        async def execute(self):
            for k in self.ops:
                store[k] = store.get(k, 0) + 1

    class FakeRedis:
        async def mget(self, keys):
            return [store.get(k) for k in keys]

        def pipeline(self, transaction=True):
            return Pipe()

        async def delete(self, *keys):
            for k in keys:
                store.pop(k, None)

    monkeypatch.setattr(env, "redis_url", "redis://fake/0")
    monkeypatch.setattr(users, "_redis_client", [FakeRedis()])

    async def go():
        for _ in range(8):
            await users.failed("em:z@example.com")
        return await users.too_many("em:z@example.com"), users._fails.get("em:z@example.com")

    hit, mem = asyncio.run(go())
    assert hit is True and not mem and store["rl:em:z@example.com"] == 8     # counted in Redis, not in memory


def test_sec04_x_real_ip_only_from_trusted_proxy():
    from app.users import ip_of

    class Req:
        def __init__(self, peer, real):
            self.client = type("C", (), {"host": peer})()
            self.headers = {"x-real-ip": real} if real else {}

    assert ip_of(Req("127.0.0.1", "203.0.113.9")) == "203.0.113.9"        # nginx on the host
    assert ip_of(Req("172.18.0.1", "203.0.113.9")) == "203.0.113.9"       # Docker bridge
    assert ip_of(Req("198.51.100.7", "1.2.3.4")) == "198.51.100.7"        # a direct caller can't pick its IP
    assert ip_of(Req("198.51.100.7", None)) == "198.51.100.7"


# ---- SEC-05: withdrawals -------------------------------------------------------------------------------------
class FakeWithdrawExec:
    """Stands in for JupiterExecutor in the withdrawal endpoint. Nothing reaches any network."""

    instances: list["FakeWithdrawExec"] = []
    sigs: list[str] = []
    states: dict[str, str] = {}
    broadcast_result = "confirmed"

    def __init__(self, s, live, private_key=None):
        self.signed: list[tuple[str, int]] = []
        FakeWithdrawExec.instances.append(self)

    async def sol_balance(self):
        return 2.0

    async def sign_transfer(self, to, lamports):
        import uuid

        sig = f"sig-{uuid.uuid4().hex}"
        self.signed.append((to, lamports, sig))
        FakeWithdrawExec.sigs.append(sig)
        return "raw", sig, 1_000

    async def broadcast_transfer(self, raw, sig, last_valid, wait_s=40.0):
        return FakeWithdrawExec.broadcast_result

    async def tx_state(self, sig, last_valid):
        return FakeWithdrawExec.states.get(sig, "pending")

    async def close(self):
        pass


@pytest.fixture()
def fake_withdraw(env, monkeypatch):
    from app import accounts, live
    from app.api import me as me_api

    from app import users

    FakeWithdrawExec.instances, FakeWithdrawExec.states, FakeWithdrawExec.sigs = [], {}, []
    FakeWithdrawExec.broadcast_result = "confirmed"
    real_check = users.totp_check

    def check(secret, code, last_step, now=None):
        # "next" stands for the next code from the app: the 30 s window would otherwise run out mid-test
        if code == "next":
            return (last_step or 0) + 1
        return real_check(secret, code, last_step, now)
    monkeypatch.setattr(users, "totp_check", check)
    monkeypatch.setattr(live, "JupiterExecutor", FakeWithdrawExec)
    monkeypatch.setattr(accounts, "private_key_for", lambda a, s: "k")
    monkeypatch.setattr(me_api, "tell_admin", _quiet)
    monkeypatch.setattr(env, "live_mode", "live")
    return FakeWithdrawExec


def _withdraw(c, secret, offset, sol=0.5):
    return c.post("/api/me/account/withdraw", json={"password": "a-long-password", "to": DEST, "sol": sol,
                                                   "code": "next"})


def test_sec05_unknown_outcome_blocks_a_second_send_until_settled(fake_withdraw):
    from app.db import SessionLocal
    from app.models import Withdrawal

    with TestClient(app) as c:
        uid, secret = _with_2fa(c, "wd1@example.com")
        fake_withdraw.broadcast_result = "pending"         # sent, not confirmed in time
        r = _withdraw(c, secret, 1)
        assert r.status_code == 200 and r.json()["status"] == "unknown" and "do not send again" in r.json()["message"]
        # a retry (double click, impatient user) while it may still land: refused, nothing signed again
        r = _withdraw(c, secret, 2)
        assert r.status_code == 409
        assert sum(len(i.signed) for i in fake_withdraw.instances) == 1
        # it never landed and its blockhash expired: settled as failed, a new withdrawal may go
        fake_withdraw.states[fake_withdraw.sigs[0]] = "expired"
        fake_withdraw.broadcast_result = "confirmed"
        r = _withdraw(c, secret, 3)
        assert r.status_code == 200 and r.json()["status"] == "confirmed"

        async def rows():
            async with SessionLocal() as s:
                return [(w.signature, w.status) for w in (await s.execute(
                    select(Withdrawal).where(Withdrawal.user_id == uid).order_by(Withdrawal.id))).scalars()]

        assert c.portal.call(rows) == [(fake_withdraw.sigs[0], "failed"), (fake_withdraw.sigs[1], "confirmed")]


def test_sec05_signature_is_stored_before_the_broadcast(fake_withdraw, monkeypatch):
    from app.db import SessionLocal
    from app.models import Withdrawal

    seen = {}

    async def broadcast(self, raw, sig, last_valid, wait_s=40.0):
        async with SessionLocal() as s:
            w = (await s.execute(select(Withdrawal).where(Withdrawal.signature == sig))).scalars().first()
            seen["row"] = (w.status, w.last_valid_height) if w else None
        return "confirmed"

    monkeypatch.setattr(fake_withdraw, "broadcast_transfer", broadcast)
    with TestClient(app) as c:
        _, secret = _with_2fa(c, "wd2@example.com")
        assert _withdraw(c, secret, 1).status_code == 200
    assert seen["row"] == ("sent", 1_000)


def test_sec05_one_withdrawal_in_flight_per_account_at_database_level():
    from sqlalchemy.exc import IntegrityError

    from app.models import Withdrawal

    async def body(sess):
        sess.add(Withdrawal(account="u1", to_address=DEST, lamports=1, status="unknown"))
        await sess.commit()
        sess.add(Withdrawal(account="u1", to_address=DEST, lamports=1, status="pending"))
        with pytest.raises(IntegrityError):
            await sess.commit()
        await sess.rollback()
        sess.add(Withdrawal(account="u1", to_address=DEST, lamports=1, status="confirmed"))   # settled ones: fine
        sess.add(Withdrawal(account="u2", to_address=DEST, lamports=1, status="pending"))     # other account
        await sess.commit()
        return True

    assert _db(body)


def test_sec05_withdraw_amount_must_be_finite(fake_withdraw):
    with TestClient(app) as c:
        _, secret = _with_2fa(c, "wd3@example.com")
        r = c.post("/api/me/account/withdraw", headers={"Content-Type": "application/json"},
                   content='{"password": "a-long-password", "to": "%s", "sol": NaN, "code": "%s"}'
                   % (DEST, _code(secret, 1)))
        assert r.status_code == 422
        assert not any(i.signed for i in fake_withdraw.instances)


# ---- SEC-06: at most once per leader trade; one trader per database -----------------------------------------------
def test_sec06_cursor_moves_before_the_swap():
    from app.live import CopyEngine, _get

    x = FakeExec()

    async def body(sess):
        eng = CopyEngine(x, _s())
        await eng.step(sess)                     # first run sets the cursor
        t = _trade(mint="ONCE")
        sess.add(t)
        await sess.commit()

        async def crash(session, trade):
            raise RuntimeError("process killed mid-swap")
        eng._on_buy = crash
        with pytest.raises(RuntimeError):
            await eng.step(sess)
        await sess.rollback()
        cur = await _get(sess, eng.cursor)
        eng._on_buy = CopyEngine._on_buy.__get__(eng)
        await eng.step(sess)                     # the restart: the same trade is NOT bought again
        return int(cur), t.id

    cur, tid = _db(body)
    assert cur == tid and not [c for c in x.calls if c[0] == "buy"]


def test_sec06_trading_lease_is_exclusive():
    from app.live import hold_lease, release_lease

    async def body(sess):
        a = await hold_lease(sess, "live-trader", "A", ttl=60)
        b = await hold_lease(sess, "live-trader", "B", ttl=60)
        a2 = await hold_lease(sess, "live-trader", "A", ttl=60)        # renewal
        expired = await hold_lease(sess, "x", "A", ttl=-1)              # an expired lease ...
        taken = await hold_lease(sess, "x", "B", ttl=60)                # ... can be taken over
        await release_lease(sess, "live-trader", "B")                   # not B's: nothing happens
        still = await hold_lease(sess, "live-trader", "B", ttl=60)
        await release_lease(sess, "live-trader", "A")                   # clean stop of A
        after = await hold_lease(sess, "live-trader", "B", ttl=60)
        return a, b, a2, expired, taken, still, after

    assert _db(body) == (True, False, True, True, True, False, True)


# ---- SEC-09: Telegram owner group -----------------------------------------------------------------------------------
def test_sec09_owner_group_needs_an_owner_sender():
    from app.telegram_alerts import owner_chat_ok

    assert owner_chat_ok(12345, "12345", None, [])                          # private chat with the owner
    assert not owner_chat_ok(999, "12345", "999", [])                       # another chat
    assert not owner_chat_ok(-100777, "-100777", "555", [])                 # group, ids not configured
    assert not owner_chat_ok(-100777, "-100777", "555", ["12345"])          # group member, not an owner
    assert owner_chat_ok(-100777, "-100777", "12345", ["12345"])            # the owner in the group
    assert not owner_chat_ok(-100777, "-100777", None, ["12345"])           # channel post: no sender


# ---- SEC-10: password reset token -----------------------------------------------------------------------------------
def test_sec10_reset_token_single_use_and_expiry(env):
    from datetime import timedelta

    from app.db import SessionLocal
    from app.models import PasswordReset, User
    from app.users import _now, _token_hash, use_reset_token

    async def go():
        async with SessionLocal() as s:
            u = User(email="reset-unit@example.com", name="R", password_hash="x", status="active")
            s.add(u)
            await s.flush()
            s.add(PasswordReset(token_hash=_token_hash("live-token"), user_id=u.id, created_by="t",
                                expires_at=_now() + timedelta(minutes=5)))
            s.add(PasswordReset(token_hash=_token_hash("old-token"), user_id=u.id, created_by="t",
                                expires_at=_now() - timedelta(minutes=1)))
            await s.commit()
            first = await use_reset_token(s, "live-token")
            await s.commit()
            second = await use_reset_token(s, "live-token")
            expired = await use_reset_token(s, "old-token")
            return first is not None, second, expired

    with TestClient(app) as c:
        assert c.portal.call(go) == (True, None, None)


# ---- SEC-11: headers -----------------------------------------------------------------------------------------------
def test_sec11_account_responses_are_never_cached(env):
    with TestClient(app) as c:
        r = c.get("/api/me")
        assert r.headers.get("cache-control") == "no-store" and r.headers.get("x-content-type-options") == "nosniff"
        assert c.get("/api/live/admin/status").headers.get("cache-control") == "no-store"


# ---- SEC-12: WebSocket limits ------------------------------------------------------------------------------------
def test_sec12_websocket_oversized_message_closes(env):
    from starlette.websockets import WebSocketDisconnect

    with TestClient(app) as c:
        with c.websocket_connect("/ws/live-signals") as ws:
            assert ws.receive_json()["type"] == "hello"
            ws.send_text("x" * 5_000)
            with pytest.raises(WebSocketDisconnect):
                for _ in range(5):
                    ws.receive_json()


# ---- SEC-14: price orders -------------------------------------------------------------------------------------------
def test_sec14_order_validation_refuses_non_finite():
    from app.orders import validate

    m = "So11111111111111111111111111111111111111112"
    assert validate(m, "below", math.nan, 10, 5, None, None, None, None, None)
    assert validate(m, "below", 1.0, 10, 5, math.inf, None, None, None, None)
    assert validate(m, "below", 1.0, 10, 5, None, None, math.nan, None, None)
    assert validate(m, "below", 1.0, 10, 5, None, None, None, None, None) is None


# ---- SEC-13: provider URLs ----------------------------------------------------------------------------------------
def test_sec13_provider_urls_must_be_plain_https():
    from app.scanner_worker import _https

    assert _https("https://dexscreener.com/solana/abc") == "https://dexscreener.com/solana/abc"
    for bad in ("javascript:alert(1)", "data:text/html,x", "http://x.io", 'https://x.io/"onerror=1', "https://a b",
                None, 5, "https://x.io/" + "a" * 600):
        assert _https(bad) is None
