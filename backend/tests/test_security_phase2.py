"""Second remediation phase: transaction-check wiring, simulation check, key versioning and rotation, money
precision, billing price guard and the withdrawal address allowlist. No network, no real transaction."""

import asyncio
import math
import os
import tempfile
from decimal import Decimal

_tmp = tempfile.mkdtemp()
os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{_tmp}/sec2.db".replace("\\", "/"))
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
from tests.test_live import _db  # noqa: E402
from tests.test_security import DEST, env, fake_withdraw, _with_2fa  # noqa: E402,F401
from tests.test_users import _code  # noqa: E402

SOL = "So11111111111111111111111111111111111111112"
MINT = "Mint111111111111111111111111111111111111111"


# ---- R1 wiring: a malicious Jupiter answer is never signed or sent --------------------------------------------
def _jup_exec(tx_b64, sends, sims=None, **settings):
    import httpx
    import respx
    from solders.keypair import Keypair

    import app.live as live_mod
    from app.live import JupiterExecutor

    kp = Keypair()

    def rpc(req):
        import json as _json

        m = _json.loads(req.content)["method"]
        sends.append(m)
        if m == "simulateTransaction":
            return httpx.Response(200, json={"result": {"value": sims or {"err": "unexpected"}}})
        if m == "sendTransaction":
            return httpx.Response(200, json={"result": "SIG"})
        if m == "getSignatureStatuses":
            return httpx.Response(200, json={"result": {"value": [{"confirmationStatus": "confirmed", "err": None}]}})
        return httpx.Response(200, json={"result": None})

    mock = respx.mock(assert_all_called=False)
    mock.post("https://rpc.test/").mock(side_effect=rpc)
    mock.post("https://jup.test/swap/v1/swap").mock(side_effect=lambda req: httpx.Response(
        200, json={"swapTransaction": tx_b64(kp), "lastValidBlockHeight": 10**12}))
    x = JupiterExecutor(Settings(jupiter_api_url="https://jup.test", live_rpc_url="https://rpc.test/", **settings),
                        live=True, private_key=str(kp))
    live_mod.JUPITER = live_mod.JupiterGate(interval=0)
    return x, kp, mock


def test_r1_malicious_jupiter_route_is_not_signed_or_sent():
    from app.live import SwapError

    sends = []
    # the builder answers with a route that pays into an attacker's account
    from solders.keypair import Keypair
    attacker = str(Keypair().pubkey())

    x, kp, mock = _jup_exec(lambda k: _with_dest(k, attacker), sends)

    async def go():
        try:
            exp = x._expect("buy", MINT, 1_000, "jupiter")
            return await x._send({"inAmount": "100", "otherAmountThreshold": "1"}, exp, sim=(0, 1.0))
        finally:
            await x.close()

    with mock:
        with pytest.raises(SwapError, match="refused"):
            asyncio.run(go())
    assert "sendTransaction" not in sends and "simulateTransaction" not in sends


def _with_dest(kp, dest):
    """A Jupiter route whose user destination account is someone else's."""
    import base64
    import struct

    from solders.hash import Hash
    from solders.instruction import AccountMeta, Instruction
    from solders.message import MessageV0
    from solders.pubkey import Pubkey
    from solders.signature import Signature
    from solders.transaction import VersionedTransaction

    from app.tx_guard import JUP_ROUTE, JUPITER_V6, TOKEN_PROGRAM
    from tests.solana_fakes import _ata

    jup = Pubkey.from_string(JUPITER_V6)
    me = str(kp.pubkey())
    data = JUP_ROUTE + struct.pack("<I", 0) + struct.pack("<QQHB", 100, 5000, 1500, 0)
    ix = Instruction(jup, data, [
        AccountMeta(Pubkey.from_string(TOKEN_PROGRAM), False, False), AccountMeta(kp.pubkey(), True, False),
        AccountMeta(_ata(me, SOL), False, True), AccountMeta(Pubkey.from_string(dest), False, True),
        AccountMeta(jup, False, False), AccountMeta(Pubkey.from_string(MINT), False, False),
        AccountMeta(jup, False, False), AccountMeta(Pubkey.new_unique(), False, False), AccountMeta(jup, False, False)])
    msg = MessageV0.try_compile(kp.pubkey(), [ix], [], Hash.default())
    return base64.b64encode(bytes(VersionedTransaction.populate(msg, [Signature.default()]))).decode()


def test_r1_simulation_check_refuses_a_buy_that_costs_more_than_asked():
    from tests.solana_fakes import jupiter_tx

    from app.live import SwapError

    sends = []
    x, kp, mock = _jup_exec(lambda k: jupiter_tx(k.pubkey(), SOL, MINT, 100), sends)

    async def simulate(raw, mint):
        return 500, int(0.5 * 1e9), None          # tokens arrive, but 0.5 SOL left (1.0 before): costs 0.5 SOL

    x._simulate_buy = simulate

    async def go():
        try:
            return await x._send({"inAmount": "100", "otherAmountThreshold": "1"}, x._expect("buy", MINT, 1_000, "jupiter"), sim=(0, 1.0))
        finally:
            await x.close()

    with mock:
        with pytest.raises(SwapError, match="simulation"):
            asyncio.run(go())
    assert "sendTransaction" not in sends


def test_r1_simulation_unavailable_fails_closed_and_a_good_swap_is_sent():
    from tests.solana_fakes import jupiter_tx

    from app.live import SwapError

    sends = []
    x, kp, mock = _jup_exec(lambda k: jupiter_tx(k.pubkey(), SOL, MINT, 100), sends)

    async def broken(raw, mint):
        raise RuntimeError("rpc down")

    async def fine(raw, mint):
        return 500, int(1e9) - 100 - 10_000, None

    async def go(sim):
        x._simulate_buy = sim
        return await x._send({"inAmount": "100", "otherAmountThreshold": "1"}, x._expect("buy", MINT, 1_000, "jupiter"), sim=(0, 1.0))

    async def both():
        try:
            with pytest.raises(SwapError, match="simulation unavailable"):
                await go(broken)
            assert "sendTransaction" not in sends
            return await go(fine)
        finally:
            await x.close()

    with mock:
        sig, ok = asyncio.run(both())
    assert ok and "sendTransaction" in sends


def test_r1_send_without_an_expectation_is_refused():
    from tests.solana_fakes import pumpswap_tx

    from app.live import SwapError

    sends = []
    x, kp, mock = _jup_exec(lambda k: "", sends)

    async def go():
        try:
            await x._send_tx(pumpswap_tx(kp.pubkey(), MINT, "sell", 10, 1))
        finally:
            await x.close()

    with mock:
        with pytest.raises(SwapError, match="nothing to check"):
            asyncio.run(go())
    assert sends == []


# ---- R5: versioned encryption keys -------------------------------------------------------------------------------
def test_r5_legacy_tokens_stay_readable_and_new_keys_are_tagged():
    from app.accounts import AccountError, decrypt_key, encrypt_key, key_id_of

    k1, k2 = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    old = Settings(live_key_encryption_key=k1)
    legacy = encrypt_key(old, "secret-1")
    assert not legacy.startswith("k:") and key_id_of(legacy) == "v1"          # unchanged format (rollback-safe)
    assert Fernet(k1.encode()).decrypt(legacy.encode()) == b"secret-1"        # the old code can still read it
    new = Settings(live_key_encryption_key=k1, live_key_encryption_keys={"v2": k2}, live_key_encryption_key_id="v2")
    tagged = encrypt_key(new, "secret-2")
    assert tagged.startswith("k:v2:") and key_id_of(tagged) == "v2"
    assert decrypt_key(new, tagged) == "secret-2" and decrypt_key(new, legacy) == "secret-1"
    with pytest.raises(AccountError):
        decrypt_key(old, tagged)                    # v2 not configured: refused, not guessed
    with pytest.raises(AccountError):
        key_id_of("k:")


def test_r5_rotation_dry_run_writes_nothing_and_apply_is_all_or_nothing(monkeypatch):
    from app import admin_tools
    from app.accounts import decrypt_key, encrypt_key, key_id_of
    from app.models import TradingAccount, User

    k1, k2 = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    s = get_settings()
    monkeypatch.setattr(s, "live_key_encryption_key", k1)
    monkeypatch.setattr(s, "live_key_encryption_keys", {})
    monkeypatch.setattr(s, "live_key_encryption_key_id", "v1")

    async def body(sess):
        from sqlalchemy.ext.asyncio import async_sessionmaker

        factory = async_sessionmaker(sess.bind, expire_on_commit=False)
        sess.add(TradingAccount(name="rot", size_usd=1, max_open_usd=2, max_daily_loss_usd=1, key_source="db",
                                key_enc=encrypt_key(s, "wallet-secret"), leaders=[]))
        sess.add(User(email="rot@example.com", name="R", password_hash="x", totp_secret_enc=encrypt_key(s, "JBSWY3DP")))
        await sess.commit()
        monkeypatch.setattr(s, "live_key_encryption_keys", {"v2": k2})
        monkeypatch.setattr(s, "live_key_encryption_key_id", "v2")
        dry = await admin_tools.rotate_keys(apply=False, session_factory=factory)
        a = (await sess.execute(select(TradingAccount).where(TradingAccount.name == "rot"))).scalars().one()
        await sess.refresh(a)
        still_v1 = key_id_of(a.key_enc)
        done = await admin_tools.rotate_keys(apply=True, session_factory=factory)
        await sess.refresh(a)
        u = (await sess.execute(select(User).where(User.email == "rot@example.com"))).scalars().one()
        await sess.refresh(u)
        again = await admin_tools.rotate_keys(apply=True, session_factory=factory)
        return dry, still_v1, done, key_id_of(a.key_enc), decrypt_key(s, a.key_enc), decrypt_key(s, u.totp_secret_enc), again

    dry, still_v1, done, kid, wallet, totp, again = _db(body)
    assert dry == {"wallet_keys": 1, "two_step_secrets": 1, "already_current": 0} and still_v1 == "v1"
    assert done["wallet_keys"] == 1 and kid == "v2" and wallet == "wallet-secret" and totp == "JBSWY3DP"
    assert again == {"wallet_keys": 0, "two_step_secrets": 0, "already_current": 2}


# ---- financial precision ------------------------------------------------------------------------------------------
def test_money_conversions_are_exact():
    from app.money import cents, sol_to_lamports, usd_to_lamports

    assert sol_to_lamports(0.1) == 100_000_000 and sol_to_lamports(0.3) == 300_000_000
    assert sol_to_lamports(1.000000001) == 1_000_000_001
    assert sol_to_lamports(0.0000000019) == 1                 # rounds down: never more than asked
    assert int(round(0.29 * 1e9)) == 290_000_000 and sol_to_lamports(0.29) == 290_000_000
    assert usd_to_lamports(10, 150) == 66_666_667             # rounds up: a bill is never paid short
    assert cents(2.675) == 2.68 and round(2.675, 2) == 2.67   # half up, unlike float round()
    assert cents(0.1 + 0.2) == 0.3
    for bad in (math.nan, math.inf, None, True, "abc"):
        with pytest.raises(ValueError):
            sol_to_lamports(bad)
    with pytest.raises(ValueError):
        usd_to_lamports(10, 0)
    assert Decimal(str(cents(1234.5649))) == Decimal("1234.56")


def test_bill_amounts_are_whole_cents_rounded_half_up():
    from app.billing import charge, discount

    share, total, hwm = charge(10.0, 20.0, 100.025, 0.0)      # 20% of 100.025 = 20.005 -> 20.01
    assert share == 20.01 and total == 30.01 and hwm == 100.025
    assert discount(19.99, 15.0) == 3.0                       # 2.9985 -> 3.00
    share, total, _ = charge(9.99, 10.0, 50.0, 60.0)          # under the high-water mark: no share
    assert share == 0.0 and total == 9.99


def test_billing_refuses_a_broken_sol_price(monkeypatch):
    from datetime import datetime, timezone

    from app import accounts, billing
    from app.billing import Bill
    from app.models import TradingAccount

    sent = []

    class X:
        async def sol_price(self):
            return 0.0001                                    # a broken quote: the bill would be huge in SOL

        async def sol_balance(self):
            return 100.0

        async def transfer_sol(self, to, lamports):
            sent.append(lamports)
            return "SIG"

        async def close(self):
            pass

    monkeypatch.setattr(accounts, "private_key_for", lambda row, s: "k")

    async def body(sess):
        sess.add(TradingAccount(name="billx", size_usd=1, max_open_usd=2, max_daily_loss_usd=1, leaders=[]))
        b = Bill(account="billx", user_id=None, period_start=datetime(2026, 1, 1, tzinfo=timezone.utc),
                 period_end=datetime(2026, 2, 1, tzinfo=timezone.utc), fee_usd=10, profit_pct=0, cum_pnl_usd=0,
                 hwm_before_usd=0, hwm_after_usd=0, share_usd=0, total_usd=10, status="due")
        sess.add(b)
        await sess.commit()

        async def notify(chat, text):
            pass
        out = await billing.collect(sess, get_settings(), {"wallet": DEST, "grace_days": 7},
                                    datetime.now(timezone.utc), lambda key: X(), notify)
        await sess.refresh(b)
        return out, b.status, b.error

    out, status, error = _db(body)
    assert sent == [] and status == "due" and "sane range" in error


# ---- withdrawal address allowlist ---------------------------------------------------------------------------------
def test_allowlist_mfa_cooldown_enforcement_and_audit(fake_withdraw, monkeypatch):
    from app.api import me as me_api

    told = []

    async def tell(request, user, text):
        told.append(text)
    monkeypatch.setattr(me_api, "_tell_user", tell)
    with TestClient(app) as c:
        uid, secret = _with_2fa(c, "allow@example.com")
        add = {"password": "a-long-password", "code": "next", "address": DEST, "label": "cold"}
        assert c.post("/api/me/withdraw-addresses", json={**add, "code": "000000"}).status_code == 401   # MFA
        assert c.post("/api/me/withdraw-addresses", json={**add, "address": "not-an-address"}).status_code == 400
        r = c.post("/api/me/withdraw-addresses", json=add)
        assert r.status_code == 200 and r.json()["active"] is False                     # cooldown
        assert c.post("/api/me/withdraw-addresses", json=add).status_code == 409        # no duplicates
        assert any("becomes usable" in t for t in told)
        assert c.post("/api/me/withdraw-allowlist", json={"password": "a-long-password", "code": "next",
                                                          "enabled": True}).status_code == 200
        # on: an unknown address is refused, the new one waits for its cooldown
        r = c.post("/api/me/account/withdraw", json={"password": "a-long-password", "to": "11111111111111111111111111111112",
                                                     "sol": 0.1, "code": "next"})
        assert r.status_code == 403 and "allowlist" in r.json()["detail"]
        r = c.post("/api/me/account/withdraw", json={"password": "a-long-password", "to": DEST, "sol": 0.1,
                                                     "code": "next"})
        assert r.status_code == 423 and "usable in" in r.json()["detail"]

        async def age():                    # the cooldown passes
            from datetime import timedelta

            from app.db import SessionLocal
            from app.models import WithdrawAddress
            from app.users import _now
            async with SessionLocal() as s:
                w = (await s.execute(select(WithdrawAddress).where(WithdrawAddress.user_id == uid))).scalars().one()
                w.active_at = _now() - timedelta(minutes=1)
                await s.commit()
        c.portal.call(age)
        r = c.post("/api/me/account/withdraw", json={"password": "a-long-password", "to": DEST, "sol": 0.1,
                                                     "code": "next"})
        assert r.status_code == 200 and r.json()["status"] == "confirmed"
        # turning it off locks withdrawals (no instant switch-off-and-drain)
        assert c.post("/api/me/withdraw-allowlist", json={"password": "a-long-password", "code": "next",
                                                          "enabled": False}).status_code == 200
        assert c.get("/api/me").json()["security"]["withdraw_lock_hours"] > 23
        ids = [a["id"] for a in c.get("/api/me/withdraw-addresses").json()["addresses"]]
        assert c.post(f"/api/me/withdraw-addresses/{ids[0]}/remove",
                      json={"password": "a-long-password", "code": "next"}).status_code == 200
        assert c.get("/api/me/withdraw-addresses").json()["addresses"] == []
        actions = {e["action"] for e in c.get("/api/live/audit?q=withdraw&limit=500",
                                              headers={"X-Live-Password": "admin-pass-123"}).json()["entries"]
                   if e["actor"] == f"user:{uid}"}
    assert {"withdraw_address_added", "withdraw_allowlist_on", "withdraw_allowlist_off",
            "withdraw_address_removed", "withdraw"} <= actions


def test_allowlist_needs_two_step_codes(env, monkeypatch):
    from app.api import me as me_api
    from tests.test_users import _approved

    async def quiet(*a, **k):
        pass
    monkeypatch.setattr(me_api, "tell_admin", quiet)
    with TestClient(app) as c:
        _approved(c, "nomfa@example.com")
        r = c.post("/api/me/withdraw-addresses", json={"password": "a-long-password", "address": DEST})
        assert r.status_code == 403 and "two-step" in r.json()["detail"]


def test_review_withdrawal_without_last_valid_height_expires_by_age(fake_withdraw):
    """Review fix: an in-flight withdrawal with no last valid height must not block the account forever."""
    from datetime import timedelta

    from app.db import SessionLocal
    from app.models import Withdrawal
    from app.users import _now

    with TestClient(app) as c:
        uid, _ = _with_2fa(c, "agewd@example.com")

        async def stuck():
            async with SessionLocal() as s:
                s.add(Withdrawal(account=f"u{uid}", user_id=uid, to_address=DEST, lamports=1, status="unknown",
                                 signature="sig-lost-" + str(uid), last_valid_height=None,
                                 created_at=_now() - timedelta(minutes=30)))
                await s.commit()
        c.portal.call(stuck)

        async def rpc(method, params):
            return {"value": [None]}
        fake_withdraw._rpc = staticmethod(rpc)
        r = c.post("/api/me/account/withdraw", json={"password": "a-long-password", "to": DEST, "sol": 0.1,
                                                     "code": "next"})
        assert r.status_code == 200, r.text

        async def rows():
            async with SessionLocal() as s:
                return [w.status for w in (await s.execute(select(Withdrawal).where(Withdrawal.user_id == uid)
                                                           .order_by(Withdrawal.id))).scalars()]
        assert c.portal.call(rows) == ["failed", "confirmed"]
