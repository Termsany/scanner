"""Registered users' own page (/me): sign up, sign in, their trading account, settings, sells and withdrawals.

Nothing here ever returns which smart wallets an account copies: positions are stripped of the leader, the
leader-activity feed is not exposed, and exit reasons use neutral words.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response
from pydantic import BaseModel  # noqa: F401

from app.risk import StrictIn
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.models import LivePosition, TradingAccount, User, Withdrawal
from app.notify import tell_admin
from app.users import (EMAIL_RE, COOKIE, CurrentUser, _DUMMY, audit, check_password, clear_cookie, cleared,
                       end_all_sessions, end_session, failed, hash_password, ip_of, new_session, password_problem,
                       set_cookie, too_many, user_by_email)

router = APIRouter(prefix="/api/me", tags=["me"])
Session = Annotated[AsyncSession, Depends(get_session)]

EXIT_WORDS = {"leader_sold": "exit signal", "leader_trim": "partial exit", "take_capital": "capital taken",
              "sold_by_hand": "sold by hand", "manual": "sold from page", "max_hold": "max hold time",
              "time_stop": "time limit"}
_withdraw_lock = asyncio.Lock()


def _enabled() -> None:
    if not get_settings().users_enabled:
        raise HTTPException(404, "Accounts are not open")


# ---- sign up / in / out ------------------------------------------------------------
class RegisterIn(StrictIn):
    email: str
    password: str
    name: str = ""
    lang: str = "ar"
    accept_terms: bool = False
    coupon: str | None = None


class LoginIn(StrictIn):
    email: str
    password: str
    code: str | None = None       # two-step code: required for an admin who turned them on
    recovery_code: str | None = None   # instead of `code`, when the authenticator is lost (single use)


@router.post("/register")
async def register(body: RegisterIn, request: Request, response: Response, session: Session) -> dict[str, Any]:
    _enabled()
    s = get_settings()
    ip = ip_of(request)
    if not s.users_registration_open:
        raise HTTPException(403, "Sign-ups are closed")
    if await too_many("reg:" + ip):
        raise HTTPException(429, "Too many sign-ups from here, try again later")
    email = body.email.strip().lower()
    if not EMAIL_RE.fullmatch(email):
        raise HTTPException(400, "Enter a valid email")
    if problem := password_problem(body.password):
        raise HTTPException(400, problem)
    if await user_by_email(session, email):
        raise HTTPException(400, "This email is already registered: sign in instead")
    from app.billing import get_config

    if (await get_config(session, s))["enabled"] and not body.accept_terms:
        raise HTTPException(400, "Accept the fees and terms to sign up")
    if body.coupon and body.coupon.strip() and await too_many("coupon:" + ip):
        raise HTTPException(429, "Too many wrong codes, try again later")
    await failed("reg:" + ip)                       # counts sign-ups per IP (limits mass registration)
    user = User(email=email, name=body.name.strip()[:80], password_hash=hash_password(body.password),
                lang="en" if body.lang == "en" else "ar",
                terms_accepted_at=datetime.now(timezone.utc) if body.accept_terms else None)
    session.add(user)
    await session.flush()
    if body.coupon and body.coupon.strip():
        from app.billing import BillingError, apply_coupon

        try:
            await apply_coupon(session, user, body.coupon)
        except BillingError as exc:
            await session.rollback()
            await failed("coupon:" + ip)
            raise HTTPException(400, str(exc)) from None
    await audit(session, f"user:{user.id}", "register", email, ip=ip)
    token = await new_session(session, user)
    await session.commit()
    set_cookie(response, token)
    await tell_admin(f"👤 New sign-up waiting for approval: {email} (IP {ip}). Approve or block it on /accounts.")
    return {"ok": True, "status": user.status}


@router.post("/login")
async def login(body: LoginIn, request: Request, response: Response, session: Session) -> dict[str, Any]:
    _enabled()
    ip, email = ip_of(request), body.email.strip().lower()
    if await too_many("ip:" + ip, "em:" + email):
        raise HTTPException(429, "Too many wrong passwords, try again in 15 minutes")
    user = await user_by_email(session, email)
    if user is None:
        check_password(body.password, _DUMMY)
        await failed("ip:" + ip, "em:" + email)
        raise HTTPException(401, "Wrong email or password")
    if not check_password(body.password, user.password_hash):
        await failed("ip:" + ip, "em:" + email)
        await audit(session, f"user:{user.id}", "login_failed", ip=ip)
        await session.commit()
        raise HTTPException(401, "Wrong email or password")
    if user.status == "blocked":
        raise HTTPException(403, "This account is blocked")
    mfa, codes_left = False, None
    if user.role == "admin" and user.totp_enabled:
        # the password was right; the admin also needs the code from their authenticator app, or a recovery code
        if (body.recovery_code or "").strip():
            codes_left = await _use_recovery_code(session, user, body.recovery_code, request, "sign-in")
        elif not (body.code or "").strip():
            raise HTTPException(401, "Two-step code required")
        else:
            await _check_code(session, user, body.code, request)
        mfa = True
    await cleared("ip:" + ip, "em:" + email)
    from datetime import datetime, timezone

    user.last_login_at = datetime.now(timezone.utc)
    token = await new_session(session, user, mfa=mfa)
    await audit(session, f"user:{user.id}", "login", "recovery_code" if codes_left is not None else "", ip=ip)
    await session.commit()
    set_cookie(response, token)
    out: dict[str, Any] = {"ok": True, "status": user.status, "role": user.role}
    if codes_left is not None:
        out["recovery_codes_left"] = codes_left
    return out


@router.post("/logout")
async def logout(response: Response, session: Session,
                 alpha_session: Annotated[str | None, Cookie()] = None) -> dict[str, bool]:
    await end_session(session, alpha_session)
    await session.commit()
    clear_cookie(response)
    return {"ok": True}


class PasswordIn(StrictIn):
    current: str
    new: str


@router.post("/password")
async def change_password(body: PasswordIn, user: CurrentUser, request: Request, response: Response,
                          session: Session, alpha_session: Annotated[str | None, Cookie()] = None) -> dict[str, bool]:
    from app.users import session_row

    await _confirm(user, body.current, request)       # same lockout as every other password check
    if problem := password_problem(body.new):
        raise HTTPException(400, problem)
    current = await session_row(session, alpha_session)
    mfa = bool(current and current.mfa)               # this device keeps its second-factor sign-in
    user.password_hash = hash_password(body.new)
    await end_all_sessions(session, user.id)          # signs out every other device
    token = await new_session(session, user, mfa=mfa)
    await audit(session, f"user:{user.id}", "password_changed", ip=ip_of(request))
    await session.commit()
    await tell_admin(f"🔐 {user.email} changed their password (IP {ip_of(request)}).")
    set_cookie(response, token)
    return {"ok": True}


# ---- my account ----------------------------------------------------------------------
async def _my_account(session: AsyncSession, user: User) -> TradingAccount | None:
    return (await session.execute(select(TradingAccount).where(TradingAccount.user_id == user.id)
                                  .order_by(TradingAccount.id))).scalars().first()


def _clean(p: dict[str, Any]) -> dict[str, Any]:
    """A position as the owner may see it: no leader, neutral exit words."""
    p = {k: v for k, v in p.items() if k not in ("leader_wallet", "fills", "error", "mode", "account")}
    p["exit_reason"] = EXIT_WORDS.get(p.get("exit_reason") or "", p.get("exit_reason"))
    return p


def _settings_out(a: TradingAccount) -> dict[str, Any]:
    return {"size_usd": a.size_usd, "max_open_usd": a.max_open_usd, "max_daily_loss_usd": a.max_daily_loss_usd,
            "take_capital_at_pct": a.take_capital_at_pct, "paused": a.paused,
            "caps": {"size_usd": a.cap_size_usd, "max_open_usd": a.cap_open_usd,
                     "max_daily_loss_usd": a.cap_loss_usd}}


@router.get("")
async def me(user: CurrentUser, request: Request, session: Session) -> dict[str, Any]:
    from app.api.live import BALANCE_TTL, PRICE_TTL, _cached, _mark, _pos, jupiter_prices, sol_balances
    from app.live import SOL_MINT, realized_24h

    s = get_settings()
    from app.users import withdraw_lock_left

    out: dict[str, Any] = {"user": {"email": user.email, "name": user.name, "status": user.status,
                                    "lang": "en" if user.lang == "en" else "ar"},
                           "security": {"totp_enabled": bool(user.totp_enabled),
                                        "withdraw_allowlist": bool(user.withdraw_allowlist_on),
                                        "withdraw_lock_hours": round(withdraw_lock_left(user), 1)},
                           "telegram": {"linked": bool(user.tg_chat_id), "daily": user.tg_daily is not False},
                           "account": None}
    a = await _my_account(session, user)
    if a is None or user.status != "active":
        return out
    mode = s.live_mode if s.live_mode in ("dry", "live") else "off"
    rows = (await session.execute(select(LivePosition).where(
        LivePosition.account == a.name, LivePosition.mode == mode, LivePosition.status != "failed")
        .order_by(LivePosition.opened_at.desc()).limit(200))).scalars().all()
    opened = [_pos(p) for p in rows if p.status == "open"]
    closed = [_pos(p) for p in rows if p.status == "closed"]
    http: httpx.AsyncClient = request.app.state.http
    mints = sorted({p["token_address"] for p in opened} | {SOL_MINT})
    prices = await _cached("px:" + ",".join(mints), PRICE_TTL, lambda: jupiter_prices(http, mints)) or {}
    for p in opened:
        _mark(p, prices.get(p["token_address"]))
    sol_usd = (prices.get(SOL_MINT) or {}).get("usd")
    bal = None
    if a.pubkey:
        bal = ((await _cached("bal:" + a.pubkey, BALANCE_TTL, lambda: sol_balances(http, [a.pubkey]))) or {}
               ).get(a.pubkey)
    marked = [p for p in opened if p.get("unrealized_usd") is not None]
    out["account"] = {
        "name": a.name, "enabled": a.enabled, "pubkey": a.pubkey, "mode": mode,
        "key_revealed": bool(a.key_revealed), "sol_balance": bal, "sol_usd": sol_usd,
        "sol_balance_usd": bal * sol_usd if bal is not None and sol_usd else None,
        "settings": _settings_out(a),
        "realized_usd": sum(p["pnl_usd"] or 0 for p in closed),
        "realized_24h": await realized_24h(session, mode, a.name),
        "unrealized_usd": sum(p["unrealized_usd"] for p in marked) if marked else None,
        "open_cost_usd": sum(p["cost_usd"] for p in opened),
        "open": [_clean(p) for p in opened], "closed": [_clean(p) for p in closed[:100]],
    }
    from app.users import account_stats

    out["account"]["stats"] = await account_stats(session, a.name, mode)
    out["account"]["billing"] = await _my_billing(session, a, mode)
    return out


async def _my_billing(session: AsyncSession, a: TradingAccount, mode: str) -> dict[str, Any] | None:
    from app.billing import Bill, bill_out, cum_pnl, estimate, get_config

    cfg = await get_config(session)
    if not cfg["enabled"]:
        return None
    now = datetime.now(timezone.utc)
    bills = (await session.execute(select(Bill).where(Bill.account == a.name).order_by(Bill.id.desc()).limit(12))
             ).scalars().all()
    from app.billing import coupon_pct

    user = await session.get(User, a.user_id) if a.user_id else None
    est = estimate(a, cfg, await cum_pnl(session, a.name, mode, now),
                   await cum_pnl(session, a.name, mode, a.billing_anchor or now), now, coupon_pct(user))
    if bills:
        est["trial"] = False          # the next period has not started yet, but the trial is long over
    has = coupon_pct(user) > 0
    return {"fee_usd": cfg["fee_usd"], "profit_pct": cfg["profit_pct"], "grace_days": cfg["grace_days"],
            "hold": bool(a.billing_hold), "current": est,
            "coupon": {"code": user.coupon_code, "percent": user.coupon_pct,
                       "months_left": user.coupon_months_left} if has else None,
            "bills": [{k: v for k, v in bill_out(b).items() if k not in ("user_id", "account", "attempts")}
                      for b in bills]}


class CouponIn(StrictIn):
    code: str


@router.post("/coupon")
async def use_coupon(body: CouponIn, user: CurrentUser, request: Request, session: Session) -> dict[str, Any]:
    """Apply a discount code: % off the monthly fee (not the profit share). One active code per user."""
    from app.billing import BillingError, apply_coupon

    ip = ip_of(request)
    if await too_many("coupon:" + ip, f"coupon:u{user.id}"):
        raise HTTPException(429, "Too many wrong codes, try again later")
    try:
        c = await apply_coupon(session, user, body.code)
    except BillingError as exc:
        await failed("coupon:" + ip, f"coupon:u{user.id}")
        raise HTTPException(400, str(exc)) from None
    await audit(session, f"user:{user.id}", "coupon", c.code, {"percent": c.percent, "months": c.months}, ip)
    await session.commit()
    return {"code": c.code, "percent": c.percent, "months": c.months}


@router.get("/terms")
async def terms(session: Session) -> dict[str, Any]:
    """Public: the fees shown on the sign-up page."""
    from app.billing import get_config

    cfg = await get_config(session)
    return {"billing": cfg["enabled"], "fee_usd": cfg["fee_usd"], "profit_pct": cfg["profit_pct"],
            "trial_days": cfg["trial_days"], "grace_days": cfg["grace_days"]}


class MySettingsIn(StrictIn):
    size_usd: float | None = None
    max_open_usd: float | None = None
    max_daily_loss_usd: float | None = None
    take_capital_at_pct: float | None = None
    take_capital_off: bool = False
    paused: bool | None = None


@router.patch("/account")
async def edit_my_account(body: MySettingsIn, user: CurrentUser, request: Request,
                          session: Session) -> dict[str, Any]:
    from app.accounts import AccountError, check_limits

    a = await _need_account(session, user)
    size = body.size_usd if body.size_usd is not None else a.size_usd
    max_open = body.max_open_usd if body.max_open_usd is not None else a.max_open_usd
    loss = body.max_daily_loss_usd if body.max_daily_loss_usd is not None else a.max_daily_loss_usd
    take = None if body.take_capital_off else (
        body.take_capital_at_pct if body.take_capital_at_pct is not None else a.take_capital_at_pct)
    try:
        check_limits(size, max_open, loss, take, a.max_hold_hours)
        for v, cap, what in ((size, a.cap_size_usd, "entry per trade"), (max_open, a.cap_open_usd, "trading budget"),
                             (loss, a.cap_loss_usd, "max loss")):
            if cap is not None and not v <= cap + 1e-9:          # "not <=": a NaN is over every cap
                raise AccountError(f"{what} can be at most ${cap:,.0f} for your account")
    except AccountError as exc:
        raise HTTPException(400, str(exc)) from None
    before = _settings_out(a)
    a.size_usd, a.max_open_usd, a.max_daily_loss_usd, a.take_capital_at_pct = size, max_open, loss, take
    if body.paused is not None:
        from app.live import audit_account_pause

        await audit_account_pause(session, a.name, a.paused, body.paused, actor=f"user:{user.id}", source="me",
                                  ip=ip_of(request))
        a.paused = body.paused
    await audit(session, f"user:{user.id}", "settings", a.name,
                {"before": before, "after": _settings_out(a)}, ip_of(request))
    await session.commit()
    return {"settings": _settings_out(a)}


async def _need_account(session: AsyncSession, user: User) -> TradingAccount:
    if user.status != "active":
        raise HTTPException(403, "Your account is waiting for approval")
    a = await _my_account(session, user)
    if a is None:
        raise HTTPException(404, "No trading account yet")
    return a


class ConfirmIn(StrictIn):
    password: str
    code: str | None = None       # two-step code, when 2FA is on


@router.post("/account/reveal-key")
async def reveal_key(body: ConfirmIn, user: CurrentUser, request: Request, session: Session,
                     response: Response) -> dict[str, Any]:
    """The wallet's private key, once, so the owner can import it in Phantom."""
    from app.accounts import decrypt_key
    from app.users import withdraw_lock_left

    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"

    a = await _need_account(session, user)
    await _confirm(user, body.password, request)
    await _check_code(session, user, body.code, request)
    if withdraw_lock_left(user) > 0:
        raise HTTPException(423, "Key export is locked after a security reset")
    if a.key_revealed:
        raise HTTPException(409, "The key was already shown once")
    if a.key_source != "db" or not a.key_enc:
        raise HTTPException(409, "This account's key is not stored here")
    secret = decrypt_key(get_settings(), a.key_enc)
    a.key_revealed = True
    await audit(session, f"user:{user.id}", "key_revealed", a.name, ip=ip_of(request))
    await session.commit()
    await tell_admin(f"🔑 {user.email} [{a.name}] viewed their wallet private key (IP {ip_of(request)}).")
    return {"secret": secret, "pubkey": a.pubkey}


async def _confirm(user: User, password: str, request: Request) -> None:
    ip = ip_of(request)
    if await too_many("cf:" + str(user.id)):
        raise HTTPException(429, "Too many wrong passwords, try again in 15 minutes")
    if not check_password(password or "", user.password_hash):
        await failed("cf:" + str(user.id), "ip:" + ip)
        raise HTTPException(401, "Wrong password")
    await cleared("cf:" + str(user.id))


async def _check_code(session: AsyncSession, user: User, code: str | None, request: Request) -> None:
    """A valid two-step code, spent for good before anything else happens (no replay, no race)."""
    from app.accounts import decrypt_key
    from app.users import consume_totp_step, totp_check

    if await too_many("totp:" + str(user.id)):
        raise HTTPException(429, "Too many wrong codes, try again in 15 minutes")
    if not user.totp_enabled or not user.totp_secret_enc:
        raise HTTPException(403, "Turn on two-step codes first (Security, on this page)")
    step = totp_check(decrypt_key(get_settings(), user.totp_secret_enc), code or "", user.totp_last_step)
    if step is None or not await consume_totp_step(session, user, step):
        await failed("totp:" + str(user.id), "ip:" + ip_of(request))
        raise HTTPException(401, "Wrong or already used code: wait for the next one in your authenticator app")
    await cleared("totp:" + str(user.id))


async def _use_recovery_code(session: AsyncSession, user: User, code: str | None, request: Request,
                             purpose: str) -> int:
    """Spend one recovery code (app.recovery) in place of an authenticator code. Own failure counter (8 per 15
    minutes per account, plus the IP's), audit on every try, the operator told on every use. Returns codes left."""
    from app import recovery

    ip = ip_of(request)
    if await too_many("rc:" + str(user.id)):
        raise HTTPException(429, "Too many wrong recovery codes, try again in 15 minutes")
    if not user.totp_enabled:
        raise HTTPException(403, "Two-step codes are not on for this account")
    if not await recovery.consume(session, user.id, code, ip):
        await failed("rc:" + str(user.id), "ip:" + ip)
        await audit(session, f"user:{user.id}", "recovery_code_failed", purpose, ip=ip)
        await session.commit()
        raise HTTPException(401, "Wrong or already used recovery code")
    await cleared("rc:" + str(user.id))
    left = int((await recovery.status(session, user.id))["remaining"])
    await audit(session, f"user:{user.id}", "recovery_code_used", purpose, {"remaining": left}, ip)
    await session.commit()
    await tell_admin(f"🧯 {user.email} used a recovery code for {purpose} (IP {ip}); {left} left. "
                     "If this was not you, reset their two-step codes now.")
    return left


class SellIn(StrictIn):
    share: float


@router.post("/positions/{position_id}/sell")
async def sell_mine(position_id: int, body: SellIn, user: CurrentUser, request: Request,
                    session: Session) -> dict[str, Any]:
    from app.live import request_manual_sell

    a = await _need_account(session, user)
    pos = await session.get(LivePosition, position_id)
    if pos is None or pos.account != a.name:
        raise HTTPException(404, "No such position")
    ok, note = await request_manual_sell(session, position_id, body.share)
    if not ok:
        raise HTTPException(409, note)
    await audit(session, f"user:{user.id}", "sell", a.name, {"position": position_id, "share": body.share},
                ip_of(request))
    await session.commit()
    return {"queued": True, "message": note}


class WithdrawIn(StrictIn):
    password: str
    code: str | None = None       # two-step code (required)
    to: str
    sol: float | None = None      # None = everything that can go
    all: bool = False


FEE_LAMPORTS = 5_000
KEEP_WITH_OPEN = 10_000_000       # 0.01 SOL stays while positions are open: their sells need fees


@router.post("/account/withdraw")
async def withdraw(body: WithdrawIn, user: CurrentUser, request: Request, session: Session) -> dict[str, Any]:
    from app.accounts import WALLET_RE, private_key_for
    from app.live import LAMPORTS, JupiterExecutor

    from app.users import withdraw_lock_left

    a = await _need_account(session, user)
    await _confirm(user, body.password, request)
    await _check_code(session, user, body.code, request)
    await session.commit()                       # the code is spent even if the withdrawal stops below
    if (left := withdraw_lock_left(user)) > 0:
        raise HTTPException(423, f"Withdrawals are locked for {left:.0f} more hours after a password or "
                                 "two-step reset (a safety wait)")
    to = body.to.strip()
    if not WALLET_RE.fullmatch(to):
        raise HTTPException(400, "Enter a valid Solana address to send to")
    if user.withdraw_allowlist_on:
        from app.models import WithdrawAddress

        entry = (await session.execute(select(WithdrawAddress).where(
            WithdrawAddress.user_id == user.id, WithdrawAddress.address == to,
            WithdrawAddress.removed_at.is_(None)))).scalars().first()
        if entry is None:
            raise HTTPException(403, "This address is not on your withdrawal allowlist")
        from app.users import _as_utc, _now

        if _as_utc(entry.active_at) > _now():
            left = (_as_utc(entry.active_at) - _now()).total_seconds() / 3600
            raise HTTPException(423, f"This address becomes usable in {left:.0f} hours (security wait after adding)")
    if to == a.pubkey:
        raise HTTPException(400, "That is the trading wallet itself")
    s = get_settings()
    if s.live_mode != "live":
        raise HTTPException(409, "Withdrawals work only when trading is live")
    open_n = len((await session.execute(select(LivePosition.id).where(
        LivePosition.account == a.name, LivePosition.status == "open", LivePosition.mode == "live"))).all())
    async with _withdraw_lock:
        x = JupiterExecutor(s, live=True, private_key=private_key_for(a, s))
        try:
            # 1. an earlier withdrawal still in flight is settled on-chain first, never sent again blindly
            await _settle_withdrawals(session, x, a.name)
            from app.money import sol_to_lamports

            bal = sol_to_lamports(await x.sol_balance())
            keep = FEE_LAMPORTS + (KEEP_WITH_OPEN if open_n else 0)
            room = bal - keep
            amount = room if (body.all or body.sol is None) else sol_to_lamports(body.sol)   # exact, rounds down
            if amount <= 0 or amount > room:
                raise HTTPException(400, f"You can send at most {max(room, 0) / LAMPORTS:.4f} SOL"
                                    + (" (0.01 SOL stays for the fees of your open positions)" if open_n else ""))
            # 2. the intent is written first; the partial unique index allows one in flight per account, across
            #    every API process
            w = Withdrawal(account=a.name, user_id=user.id, to_address=to, lamports=amount, status="pending")
            session.add(w)
            await audit(session, f"user:{user.id}", "withdraw_start", a.name,
                        {"to": to, "sol": amount / LAMPORTS}, ip_of(request))
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                raise HTTPException(409, "Another withdrawal from this wallet is still being confirmed: "
                                         "wait a minute and refresh") from None
            # 3. signed, and the signature stored, before the broadcast
            try:
                raw, sig, last_valid = await x.sign_transfer(to, amount)
            except Exception as exc:
                w.status, w.error = "failed", f"not signed: {str(exc)[:200]}"
                await session.commit()
                raise HTTPException(502, f"Withdrawal failed: {str(exc)[:160]}") from None
            w.status, w.signature, w.last_valid_height = "sent", sig, last_valid
            await session.commit()
            # 4. broadcast; an unclear answer is "unknown", settled by the next request, never retried blindly
            state = await x.broadcast_transfer(raw, sig, last_valid)
            w.status = {"confirmed": "confirmed", "failed": "failed"}.get(state, "unknown")
            details = {"to": to, "sol": amount / LAMPORTS, "sig": sig, "state": w.status}
            if w.status == "failed":
                await audit(session, f"user:{user.id}", "withdraw_failed", a.name, details, ip_of(request))
                await session.commit()
                await tell_admin(f"⚠️ Withdrawal by {user.email} [{a.name}] failed on-chain: "
                                 f"{amount / LAMPORTS:.4f} SOL to {to}\nhttps://solscan.io/tx/{sig}")
                raise HTTPException(502, "Withdrawal failed on-chain: nothing was sent")
            await audit(session, f"user:{user.id}", "withdraw", a.name, details, ip_of(request))
            await session.commit()
            await tell_admin(f"💸 {user.email} [{a.name}] withdrew {amount / LAMPORTS:.4f} SOL to {to} "
                             f"({w.status}, IP {ip_of(request)})\nhttps://solscan.io/tx/{sig}")
            return {"ok": True, "sol": amount / LAMPORTS, "signature": sig, "status": w.status,
                    **({"message": "Sent, still confirming: check Solscan and do not send again"}
                       if w.status == "unknown" else {})}
        finally:
            await x.close()


async def _settle_withdrawals(session: AsyncSession, x: Any, account: str) -> None:
    """Settle every in-flight withdrawal of `account` from the chain. Raises 409 while one may still land."""
    rows = (await session.execute(select(Withdrawal).where(
        Withdrawal.account == account, Withdrawal.status.in_(("pending", "sent", "unknown"))))).scalars().all()
    for w in rows:
        if w.signature is None:
            # written but never signed (the process stopped in between): nothing can be on-chain
            w.status, w.error = "failed", "stopped before signing"
            continue
        state = await x.tx_state(w.signature, w.last_valid_height)
        if state == "pending" and w.last_valid_height is None:
            # no last valid height was given: a blockhash lives ~60-90 s, so after 10 minutes with no trace of the
            # signature it can no longer land (review fix: such a row would otherwise block the account forever)
            from datetime import timedelta

            from app.users import _as_utc, _now

            if _now() - _as_utc(w.created_at) > timedelta(minutes=10):
                st = await x._rpc("getSignatureStatuses", [[w.signature], {"searchTransactionHistory": True}])
                if not ((st or {}).get("value") or [None])[0]:
                    state = "expired"
        if state == "pending":
            await session.commit()
            raise HTTPException(409, "Your last withdrawal is still being confirmed: check Solscan "
                                     f"(https://solscan.io/tx/{w.signature}) and try again in a minute")
        w.status = "confirmed" if state == "confirmed" else "failed"
        if state == "expired":
            w.error = "expired without landing"
    await session.commit()


# ---- withdrawal address allowlist ------------------------------------------------------
def _valid_address(a: str) -> bool:
    from solders.pubkey import Pubkey

    from app.accounts import WALLET_RE

    if not WALLET_RE.fullmatch(a):
        return False
    try:
        return len(bytes(Pubkey.from_string(a))) == 32
    except Exception:
        return False


async def _lock_user_row(session: AsyncSession, user: User) -> None:
    """Serialize allowlist changes of one user (row lock on PostgreSQL; SQLite serializes writers anyway)."""
    await session.execute(select(User.id).where(User.id == user.id).with_for_update())


async def _tell_user(request: Request, user: User, text: str) -> None:
    """The account owner hears about every allowlist change (Telegram when linked, else email when set up)."""
    tg = getattr(request.app.state, "telegram", None)
    try:
        if user.tg_chat_id and tg is not None:
            await tg.send(user.tg_chat_id, text)
            return
        from app.users import send_email

        await send_email(user.email, "Sirb security notice", f"<p>{text}</p>")
    except Exception:
        pass


def _addr_out(w: Any) -> dict[str, Any]:
    from app.users import _as_utc, _now

    return {"id": w.id, "address": w.address, "label": w.label, "active_at": _as_utc(w.active_at).isoformat(),
            "active": _as_utc(w.active_at) <= _now()}


@router.get("/withdraw-addresses")
async def list_withdraw_addresses(user: CurrentUser, session: Session) -> dict[str, Any]:
    from app.models import WithdrawAddress

    rows = (await session.execute(select(WithdrawAddress).where(
        WithdrawAddress.user_id == user.id, WithdrawAddress.removed_at.is_(None)).order_by(WithdrawAddress.id))
    ).scalars().all()
    return {"enabled": bool(user.withdraw_allowlist_on),
            "cooldown_hours": get_settings().withdraw_address_cooldown_hours,
            "addresses": [_addr_out(w) for w in rows]}


class AddressIn(StrictIn):
    password: str
    code: str | None = None
    address: str
    label: str = ""


@router.post("/withdraw-addresses")
async def add_withdraw_address(body: AddressIn, user: CurrentUser, request: Request,
                               session: Session) -> dict[str, Any]:
    from datetime import timedelta

    from app.models import WithdrawAddress
    from app.users import _now

    await _confirm(user, body.password, request)
    await _check_code(session, user, body.code, request)
    addr = body.address.strip()
    if not _valid_address(addr):
        raise HTTPException(400, "Enter a valid Solana address")
    a = await _my_account(session, user)
    if a is not None and addr == a.pubkey:
        raise HTTPException(400, "That is the trading wallet itself")
    s = get_settings()
    await _lock_user_row(session, user)
    rows = (await session.execute(select(WithdrawAddress).where(WithdrawAddress.user_id == user.id))).scalars().all()
    if sum(1 for w in rows if w.removed_at is None) >= s.withdraw_max_addresses:
        raise HTTPException(400, f"At most {s.withdraw_max_addresses} addresses: remove one first")
    w = next((w for w in rows if w.address == addr), None)
    active_at = _now() + timedelta(hours=s.withdraw_address_cooldown_hours)
    if w is None:
        w = WithdrawAddress(user_id=user.id, address=addr, label=body.label.strip()[:40], active_at=active_at)
        session.add(w)
    elif w.removed_at is None:
        raise HTTPException(409, "This address is already on the list")
    else:                                   # re-added: a fresh cooldown, like a new address
        w.removed_at, w.active_at, w.label = None, active_at, body.label.strip()[:40]
    await audit(session, f"user:{user.id}", "withdraw_address_added", addr, {"label": w.label}, ip_of(request))
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "This address is already on the list") from None
    msg = (f"A withdrawal address was added to your Sirb account: {addr}. It becomes usable in "
           f"{s.withdraw_address_cooldown_hours} hours. If this was not you, change your password now.")
    await _tell_user(request, user, msg)
    await tell_admin(f"📒 {user.email} added withdrawal address {addr} (IP {ip_of(request)}).")
    return _addr_out(w)


@router.post("/withdraw-addresses/{address_id}/remove")
async def remove_withdraw_address(address_id: int, body: ConfirmIn, user: CurrentUser, request: Request,
                                  session: Session) -> dict[str, bool]:
    from app.models import WithdrawAddress
    from app.users import _now

    await _confirm(user, body.password, request)
    await _check_code(session, user, body.code, request)
    await _lock_user_row(session, user)
    w = await session.get(WithdrawAddress, address_id)
    if w is None or w.user_id != user.id or w.removed_at is not None:
        raise HTTPException(404, "No such address")
    w.removed_at = _now()
    await audit(session, f"user:{user.id}", "withdraw_address_removed", w.address, ip=ip_of(request))
    await session.commit()
    await _tell_user(request, user, f"A withdrawal address was removed from your Sirb account: {w.address}.")
    return {"ok": True}


class AllowlistIn(StrictIn):
    password: str
    code: str | None = None
    enabled: bool


@router.post("/withdraw-allowlist")
async def set_withdraw_allowlist(body: AllowlistIn, user: CurrentUser, request: Request,
                                 session: Session) -> dict[str, Any]:
    """Turning it on applies at once; turning it off also locks withdrawals for WITHDRAW_LOCK_HOURS (someone with
    the password and a code must not be able to switch it off and withdraw anywhere right away)."""
    from app.users import lock_withdrawals

    await _confirm(user, body.password, request)
    await _check_code(session, user, body.code, request)
    await _lock_user_row(session, user)
    if bool(user.withdraw_allowlist_on) == body.enabled:
        return {"enabled": body.enabled}
    user.withdraw_allowlist_on = body.enabled
    if not body.enabled:
        lock_withdrawals(user)
    await audit(session, f"user:{user.id}", "withdraw_allowlist_" + ("on" if body.enabled else "off"),
                ip=ip_of(request))
    await session.commit()
    await _tell_user(request, user, "Your Sirb withdrawal allowlist was turned " + (
        "ON: withdrawals now go only to your saved addresses." if body.enabled else
        f"OFF. Withdrawals are locked for {get_settings().withdraw_lock_hours} hours. If this was not you, "
        "change your password now."))
    await tell_admin(f"📒 {user.email} turned the withdrawal allowlist {'on' if body.enabled else 'OFF'} "
                     f"(IP {ip_of(request)}).")
    return {"enabled": body.enabled}


# ---- forgot password ---------------------------------------------------------------
class ForgotIn(StrictIn):
    email: str


@router.post("/forgot")
async def forgot(body: ForgotIn, request: Request, session: Session) -> dict[str, Any]:
    """Always answers the same, so it never tells whether an email is registered."""
    from app.users import new_reset_link, send_email

    _enabled()
    ip = ip_of(request)
    if await too_many("fg:" + ip):
        raise HTTPException(429, "Too many requests, try again later")
    await failed("fg:" + ip)
    email = body.email.strip().lower()
    user = await user_by_email(session, email) if EMAIL_RE.fullmatch(email) else None
    if user is not None and user.status != "blocked":
        link = await new_reset_link(session, user)
        await audit(session, f"user:{user.id}", "reset_requested", ip=ip)
        await session.commit()
        mins = get_settings().password_reset_minutes
        sent = await send_email(email, "Reset your Sirb password · تغيير كلمة سر سرب",
                                f"<p>Someone asked to reset the password of {email}.</p>"
                                f'<p><a href="{link}">Choose a new password</a> (works once, for {mins} minutes).</p>'
                                "<p>If it wasn't you, ignore this email.</p>")
        await tell_admin(f"🔁 {email} asked to reset their password (IP {ip}). "
                         + ("A link was emailed to them." if sent else
                            f"No email service is set up: if this is really them, send them this link "
                            f"(one use, {mins} min):\n{link}"))
    return {"ok": True, "message": "If this email is registered, a reset link is on its way."}


class ResetIn(StrictIn):
    token: str
    password: str


@router.post("/reset")
async def reset_password(body: ResetIn, request: Request, response: Response, session: Session) -> dict[str, Any]:
    from app.users import lock_withdrawals, use_reset_token

    _enabled()
    ip = ip_of(request)
    if await too_many("rs:" + ip):
        raise HTTPException(429, "Too many tries, try again later")
    if problem := password_problem(body.password):
        raise HTTPException(400, problem)
    user = await use_reset_token(session, body.token)
    if user is None or user.status == "blocked":
        await failed("rs:" + ip)
        raise HTTPException(400, "This link is invalid, used or expired: ask for a new one")
    user.password_hash = hash_password(body.password)
    lock_withdrawals(user)
    await end_all_sessions(session, user.id)
    if user.role == "admin" and user.totp_enabled:
        # a reset link must not get past the admin's two-step code: sign in again with password + code
        await audit(session, f"user:{user.id}", "password_reset", ip=ip)
        await session.commit()
        await tell_admin(f"🔁 Admin {user.email} reset the password (IP {ip}). Sign-in still needs the code.")
        return {"ok": True, "withdraw_lock_hours": 0, "signin": True, "admin": True}
    token = await new_session(session, user)
    await audit(session, f"user:{user.id}", "password_reset", ip=ip)
    await session.commit()
    set_cookie(response, token)
    h = get_settings().withdraw_lock_hours
    await tell_admin(f"🔁 {user.email} reset their password (IP {ip}). Withdrawals locked for {h} h.")
    return {"ok": True, "withdraw_lock_hours": h}


# ---- two-step codes ----------------------------------------------------------------
@router.post("/2fa/setup")
async def totp_setup(body: ConfirmIn, user: CurrentUser, request: Request, session: Session) -> dict[str, Any]:
    """New secret + QR code; it takes effect only after /2fa/enable with a valid code."""
    from app.accounts import encrypt_key
    from app.users import qr_data_uri, totp_new_secret, totp_uri

    await _confirm(user, body.password, request)
    if user.totp_enabled:
        raise HTTPException(409, "Two-step codes are already on")
    secret = totp_new_secret()
    user.totp_secret_enc = encrypt_key(get_settings(), secret)
    user.totp_last_step = None
    await session.commit()
    uri = totp_uri(secret, user.email)
    return {"secret": secret, "uri": uri, "qr": qr_data_uri(uri)}


class CodeIn(StrictIn):
    code: str


@router.post("/2fa/enable")
async def totp_enable(body: CodeIn, user: CurrentUser, request: Request, session: Session,
                      alpha_session: Annotated[str | None, Cookie()] = None) -> dict[str, Any]:
    from app.accounts import decrypt_key
    from app.users import totp_check

    if user.totp_enabled:
        raise HTTPException(409, "Two-step codes are already on")
    if not user.totp_secret_enc:
        raise HTTPException(400, "Start the setup first")
    if await too_many("totp:" + str(user.id)):
        raise HTTPException(429, "Too many wrong codes, try again in 15 minutes")
    step = totp_check(decrypt_key(get_settings(), user.totp_secret_enc), body.code, None)
    if step is None:
        await failed("totp:" + str(user.id), "ip:" + ip_of(request))
        raise HTTPException(401, "That code doesn't match: check the time on your phone and try the next code")
    await cleared("totp:" + str(user.id))
    user.totp_enabled, user.totp_last_step = True, step
    from app.users import session_row

    if (current := await session_row(session, alpha_session)) is not None:
        current.mfa = True                 # the code just checked proves the second factor on this device
    await audit(session, f"user:{user.id}", "2fa_enabled", ip=ip_of(request))
    await session.commit()
    await tell_admin(f"🛡 {user.email} turned on two-step codes.")
    return {"ok": True}


class DisableIn(StrictIn):
    password: str
    code: str | None = None
    recovery_code: str | None = None   # lost phone: a recovery code instead of the authenticator code


@router.post("/2fa/disable")
async def totp_disable(body: DisableIn, user: CurrentUser, request: Request, session: Session) -> dict[str, Any]:
    from app import recovery
    from app.users import lock_withdrawals

    await _confirm(user, body.password, request)
    if (body.recovery_code or "").strip():
        await _use_recovery_code(session, user, body.recovery_code, request, "turning two-step codes off")
    else:
        await _check_code(session, user, body.code, request)
    user.totp_enabled, user.totp_secret_enc, user.totp_last_step = False, None, None
    await recovery.delete_codes(session, user.id)     # the codes belong to the authenticator they back up
    lock_withdrawals(user)
    await audit(session, f"user:{user.id}", "2fa_disabled", "recovery_code" if body.recovery_code else "",
                ip=ip_of(request))
    await session.commit()
    await tell_admin(f"⚠️ {user.email} turned OFF two-step codes (IP {ip_of(request)}). Withdrawals locked "
                     f"for {get_settings().withdraw_lock_hours} h.")
    return {"ok": True}


# ---- two-step recovery codes (app.recovery) ---------------------------------------------
@router.get("/recovery-codes")
async def recovery_codes_status(user: CurrentUser, session: Session) -> dict[str, Any]:
    """How many unused codes are left (never the codes: only their hashes are stored)."""
    from app import recovery

    return {"totp_enabled": bool(user.totp_enabled), **(await recovery.status(session, user.id))}


@router.post("/recovery-codes")
async def recovery_codes_new(body: ConfirmIn, user: CurrentUser, request: Request, response: Response,
                             session: Session, alpha_session: Annotated[str | None, Cookie()] = None
                             ) -> dict[str, Any]:
    """A new set of recovery codes, shown this once; every older code stops working. Needs: two-step codes on, a
    session signed in with a second factor within RECOVERY_RECENT_AUTH_MINUTES, the password and a fresh
    authenticator code (a recovery code cannot make new recovery codes)."""
    from datetime import timedelta

    from app import recovery
    from app.users import _as_utc, _now, session_row

    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    s = get_settings()
    ip = ip_of(request)
    if not user.totp_enabled:
        raise HTTPException(403, "Turn on two-step codes first (Security, on this page)")
    row = await session_row(session, alpha_session)
    if row is None or not row.mfa or _as_utc(row.created_at) < _now() - timedelta(
            minutes=s.recovery_recent_auth_minutes):
        await audit(session, f"user:{user.id}", "recovery_codes_refused", "not a recent second-factor sign-in", ip=ip)
        await session.commit()
        raise HTTPException(403, f"Sign out and sign in again with your two-step code (within "
                                 f"{s.recovery_recent_auth_minutes} minutes) to make new recovery codes")
    if await too_many("rcgen:" + str(user.id)):
        raise HTTPException(429, "Too many new sets, try again in 15 minutes")
    await _confirm(user, body.password, request)
    await _check_code(session, user, body.code, request)
    await failed("rcgen:" + str(user.id))               # every set counts: at most 8 sets per 15 minutes
    await _lock_user_row(session, user)                 # two requests at once: one set wins, never a mix
    codes = await recovery.replace_codes(session, user.id, s.recovery_code_count)
    await audit(session, f"user:{user.id}", "recovery_codes_generated", "", {"count": len(codes)}, ip)
    await session.commit()
    await tell_admin(f"🧯 {user.email} made a new set of {len(codes)} recovery codes (IP {ip}). "
                     "Older codes no longer work.")
    return {"codes": codes, "count": len(codes)}


# ---- Telegram ----------------------------------------------------------------------
_bot_name: list[str] = []


async def _bot_username(request: Request) -> str | None:
    tg = getattr(request.app.state, "telegram", None)
    if tg is not None and getattr(tg, "username", None):
        return tg.username
    if _bot_name:
        return _bot_name[0]
    s = get_settings()
    if not s.telegram_bot_token:
        return None
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = (await c.get(f"https://api.telegram.org/bot{s.telegram_bot_token}/getMe")).json()
        name = (r.get("result") or {}).get("username")
    except Exception:
        name = None
    if name:
        _bot_name.append(name)
    return name


@router.post("/telegram/link")
async def telegram_link(user: CurrentUser, request: Request, session: Session) -> dict[str, Any]:
    """A one-time t.me deep link (15 min). Opening it and pressing Start links this chat to the account."""
    import secrets
    from datetime import datetime, timedelta, timezone

    from app.users import _token_hash

    name = await _bot_username(request)
    if not name:
        raise HTTPException(503, "Telegram is not set up on this site")
    code = secrets.token_urlsafe(18)
    user.tg_link_hash = _token_hash(code)
    user.tg_link_expires = datetime.now(timezone.utc) + timedelta(minutes=15)
    await session.commit()
    return {"url": f"https://t.me/{name}?start=link_{code}", "bot": name}


@router.post("/telegram/unlink")
async def telegram_unlink(user: CurrentUser, request: Request, session: Session) -> dict[str, bool]:
    user.tg_chat_id, user.tg_link_hash, user.tg_link_expires = None, None, None
    await audit(session, f"user:{user.id}", "telegram_unlinked", ip=ip_of(request))
    await session.commit()
    return {"ok": True}


class DailyIn(StrictIn):
    daily: bool


@router.post("/telegram/daily")
async def telegram_daily(body: DailyIn, user: CurrentUser, session: Session) -> dict[str, bool]:
    user.tg_daily = body.daily
    await session.commit()
    return {"daily": body.daily}


class LangIn(StrictIn):
    lang: str


@router.post("/lang")
async def set_lang(body: LangIn, user: CurrentUser, session: Session) -> dict[str, str]:
    user.lang = "en" if body.lang == "en" else "ar"
    await session.commit()
    return {"lang": user.lang}



# ---- passkeys ----------------------------------------------------------------------
class PasskeyRegisterIn(StrictIn):
    state: str
    credential: dict[str, Any]
    name: str = "Passkey"


@router.post("/passkeys/register/options")
async def passkey_register_options(body: ConfirmIn, user: CurrentUser, request: Request,
                                   session: Session) -> dict[str, Any]:
    """Start adding a passkey (needs the account password)."""
    from webauthn.helpers import base64url_to_bytes

    from app.models import Passkey
    from app.passkeys import registration_options

    await _confirm(user, body.password, request)
    have = (await session.execute(select(Passkey).where(Passkey.user_id == user.id))).scalars().all()
    if len(have) >= 10:
        raise HTTPException(400, "At most 10 passkeys: remove one first")
    options, state = registration_options(user.id, user.email, [base64url_to_bytes(p.credential_id) for p in have])
    return {"options": options, "state": state}


@router.post("/passkeys/register")
async def passkey_register(body: PasskeyRegisterIn, user: CurrentUser, request: Request,
                           session: Session) -> dict[str, Any]:
    from webauthn.helpers import bytes_to_base64url

    from app.models import Passkey
    from app.passkeys import take, verify_registration

    got = take(body.state, "register")
    if got is None or got[1] != user.id:
        raise HTTPException(400, "This passkey request expired: try again")
    try:
        v = verify_registration(body.credential, got[0])
    except Exception as exc:
        raise HTTPException(400, f"The passkey could not be verified: {str(exc)[:120]}") from None
    cred_id = bytes_to_base64url(v.credential_id)
    if (await session.execute(select(Passkey.id).where(Passkey.credential_id == cred_id))).first():
        raise HTTPException(409, "This passkey is already added")
    transports = (body.credential.get("response") or {}).get("transports")
    pk = Passkey(user_id=user.id, credential_id=cred_id, public_key=bytes_to_base64url(v.credential_public_key),
                 sign_count=v.sign_count, name=(body.name or "Passkey").strip()[:60] or "Passkey",
                 transports=transports if isinstance(transports, list) else None)
    session.add(pk)
    await audit(session, f"user:{user.id}", "passkey_added", pk.name, ip=ip_of(request))
    await session.commit()
    await tell_admin(f"🔑 {user.email} added a passkey \"{pk.name}\" (IP {ip_of(request)}).")
    return {"id": pk.id, "name": pk.name}


@router.get("/passkeys")
async def passkey_list(user: CurrentUser, session: Session) -> dict[str, Any]:
    from app.models import Passkey

    rows = (await session.execute(select(Passkey).where(Passkey.user_id == user.id).order_by(Passkey.id))).scalars().all()
    return {"passkeys": [{"id": p.id, "name": p.name,
                          "created_at": p.created_at.isoformat() if p.created_at else None,
                          "last_used_at": p.last_used_at.isoformat() if p.last_used_at else None} for p in rows]}


@router.post("/passkeys/{passkey_id}/delete")
async def passkey_delete(passkey_id: int, body: ConfirmIn, user: CurrentUser, request: Request,
                         session: Session) -> dict[str, bool]:
    from app.models import Passkey

    await _confirm(user, body.password, request)
    pk = await session.get(Passkey, passkey_id)
    if pk is None or pk.user_id != user.id:
        raise HTTPException(404, "No such passkey")
    await session.delete(pk)
    await audit(session, f"user:{user.id}", "passkey_removed", pk.name, ip=ip_of(request))
    await session.commit()
    await tell_admin(f"🔑 {user.email} removed the passkey \"{pk.name}\" (IP {ip_of(request)}).")
    return {"ok": True}


@router.post("/passkeys/login/options")
async def passkey_login_options(request: Request) -> dict[str, Any]:
    from app.passkeys import authentication_options

    _enabled()
    if await too_many("pk:" + ip_of(request)):
        raise HTTPException(429, "Too many tries, try again later")
    options, state = authentication_options()
    return {"options": options, "state": state}


class PasskeyLoginIn(StrictIn):
    state: str
    credential: dict[str, Any]


@router.post("/passkeys/login")
async def passkey_login(body: PasskeyLoginIn, request: Request, response: Response, session: Session) -> dict[str, Any]:
    """Sign in with a passkey. It verifies the person on the device, so it also stands in for the two-step code."""
    from webauthn.helpers import base64url_to_bytes

    from app.models import Passkey
    from app.passkeys import take, verify_authentication

    _enabled()
    ip = ip_of(request)
    if await too_many("pk:" + ip):
        raise HTTPException(429, "Too many tries, try again later")
    got = take(body.state, "login")
    if got is None:
        raise HTTPException(400, "This sign-in request expired: try again")
    cred_id = str(body.credential.get("id") or body.credential.get("rawId") or "")
    pk = (await session.execute(select(Passkey).where(Passkey.credential_id == cred_id))).scalars().first()
    if pk is None:
        await failed("pk:" + ip)
        raise HTTPException(401, "This passkey is not registered here")
    try:
        v = verify_authentication(body.credential, got[0], base64url_to_bytes(pk.public_key), pk.sign_count)
    except Exception:
        await failed("pk:" + ip)
        raise HTTPException(401, "The passkey could not be verified") from None
    user = await session.get(User, pk.user_id)
    if user is None or user.status == "blocked":
        raise HTTPException(403, "This account is blocked")
    pk.sign_count, pk.last_used_at = v.new_sign_count, datetime.now(timezone.utc)
    user.last_login_at = datetime.now(timezone.utc)
    token = await new_session(session, user, mfa=True)     # a passkey verifies the person on the device (UV)
    await audit(session, f"user:{user.id}", "login_passkey", pk.name, ip=ip)
    await session.commit()
    set_cookie(response, token)
    await cleared("pk:" + ip)
    return {"ok": True, "status": user.status, "role": user.role}
