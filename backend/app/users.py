"""Registered users: password hashing, login sessions (httpOnly cookie), and the audit log.

Users register, then wait until the operator approves them on /accounts; approval gives them a trading account
with a fresh wallet. They never see which smart wallets their account copies.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import logging
import re
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from fastapi import Cookie, Depends, HTTPException, Request
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session
from app.models import AuditLog, User, UserSession

COOKIE = "alpha_session"
EMAIL_RE = re.compile(r"[^@\s]{1,64}@[^@\s]{1,190}\.[A-Za-z]{2,24}")
MIN_PASSWORD = 10
_N, _R, _P = 2**14, 8, 1           # scrypt cost


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${_N}${_R}${_P}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def check_password(pw: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(base64.b64decode(dk)))
        return hmac.compare_digest(got, base64.b64decode(dk))
    except Exception:
        return False


_DUMMY = hash_password(secrets.token_hex(8))   # equal work for unknown emails (no user enumeration by timing)


def password_problem(pw: str) -> str | None:
    if len(pw) < MIN_PASSWORD:
        return f"password must be at least {MIN_PASSWORD} characters"
    if len(pw) > 200:
        return "password is too long"
    return None


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def new_session(session: AsyncSession, user: User, mfa: bool = False) -> str:
    """A new login session. `mfa`: the sign-in used a second factor (two-step code or passkey)."""
    token = secrets.token_urlsafe(32)
    session.add(UserSession(token_hash=_token_hash(token), user_id=user.id, mfa=bool(mfa),
                            expires_at=_now() + timedelta(days=get_settings().user_session_days)))
    await session.execute(delete(UserSession).where(UserSession.expires_at < _now()))
    return token


async def session_row(session: AsyncSession, token: str | None) -> UserSession | None:
    if not token:
        return None
    row = await session.get(UserSession, _token_hash(token))
    return row if row is not None and _as_utc(row.expires_at) >= _now() else None


async def end_session(session: AsyncSession, token: str | None) -> None:
    if token:
        await session.execute(delete(UserSession).where(UserSession.token_hash == _token_hash(token)))


async def end_all_sessions(session: AsyncSession, user_id: int) -> None:
    await session.execute(delete(UserSession).where(UserSession.user_id == user_id))


def set_cookie(response, token: str) -> None:
    s = get_settings()
    response.set_cookie(COOKIE, token, max_age=s.user_session_days * 86400, httponly=True,
                        secure=s.auth_cookie_secure, samesite="strict", path="/")


def clear_cookie(response) -> None:
    response.delete_cookie(COOKIE, path="/")


# ---- brute-force limits (per IP and per email) ----------------------------------
# Counted in Redis when REDIS_URL is set (shared by every process and survives a restart of one of them),
# in this process's memory otherwise (tests, single-process development). Redis set but down: fail closed.
WINDOW = 15 * 60
MAX_FAILS = 8
_fails: dict[str, deque[float]] = defaultdict(deque)
_redis_client: list[Any] = []
log = logging.getLogger("users")


def _trusted(host: str | None) -> bool:
    if not host:
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return host == "testclient"            # Starlette's TestClient
    for net in get_settings().trusted_proxies:
        try:
            if addr in ipaddress.ip_network(net, strict=False):
                return True
        except ValueError:
            continue
    return False


def ip_of(request: Request) -> str:
    """The caller's IP. X-Real-IP (set by nginx) is believed only when the connection comes from a trusted proxy:
    from anyone else it is a free choice of the caller and would reset every per-IP limit."""
    peer = request.client.host if request.client else None
    if _trusted(peer):
        real = (request.headers.get("x-real-ip") or "").strip()
        if real:
            return real[:64]
    return peer or "unknown"


def _redis():
    """The limiter's Redis client. Raises (-> 503 through _limiter_down) when the ACL credentials are configured
    but unusable: the limiter never falls back to per-process memory because of a credentials problem."""
    s = get_settings()
    if not s.redis_url:
        return None
    if not _redis_client:
        import redis.asyncio as aioredis

        _redis_client.append(aioredis.from_url(s.redis_dsn(), decode_responses=True, socket_timeout=2,
                                               socket_connect_timeout=2))
    return _redis_client[0]


def _limiter_client():
    try:
        return _redis()
    except Exception as exc:  # e.g. RedisCredentialsError: unusable credentials count as "Redis down"
        _limiter_down(exc)
        return None


def _limiter_down(exc: Exception) -> None:
    log.error("rate limiter: Redis unreachable (%s)", str(exc)[:120])
    if get_settings().rate_limit_fail_closed:
        raise HTTPException(503, "Security check unavailable, try again in a minute") from None


async def too_many(*keys: str) -> bool:
    r = _limiter_client()
    if r is not None:
        try:
            vals = await r.mget(["rl:" + k for k in keys]) if keys else []
            return any(int(v or 0) >= MAX_FAILS for v in vals)
        except HTTPException:
            raise
        except Exception as exc:
            _limiter_down(exc)
    now = time.monotonic()
    for k in keys:
        q = _fails[k]
        while q and now - q[0] > WINDOW:
            q.popleft()
        if len(q) >= MAX_FAILS:
            return True
    return False


async def failed(*keys: str) -> None:
    r = _limiter_client()
    if r is not None:
        try:
            async with r.pipeline(transaction=True) as p:
                for k in keys:
                    p.incr("rl:" + k)
                    p.expire("rl:" + k, WINDOW, nx=True)
                await p.execute()
            return
        except Exception as exc:
            _limiter_down(exc)
    for k in keys:
        _fails[k].append(time.monotonic())


async def cleared(*keys: str) -> None:
    r = _limiter_client()
    if r is not None:
        try:
            await r.delete(*["rl:" + k for k in keys])
            return
        except Exception as exc:
            _limiter_down(exc)
    for k in keys:
        _fails.pop(k, None)


# ---- current user ----------------------------------------------------------------
async def current_user(request: Request, session: Annotated[AsyncSession, Depends(get_session)],
                       alpha_session: Annotated[str | None, Cookie()] = None) -> User:
    if not get_settings().users_enabled:
        raise HTTPException(404, "Accounts are not open")
    if not alpha_session:
        raise HTTPException(401, "Not signed in")
    row = await session.get(UserSession, _token_hash(alpha_session))
    if row is None or _as_utc(row.expires_at) < _now():
        raise HTTPException(401, "Session expired, sign in again")
    user = await session.get(User, row.user_id)
    if user is None or user.status == "blocked":
        raise HTTPException(403, "This account is blocked")
    return user


def _as_utc(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


CurrentUser = Annotated[User, Depends(current_user)]


async def audit(session: AsyncSession, actor: str, action: str, target: str = "",
                details: dict[str, Any] | None = None, ip: str = "") -> None:
    session.add(AuditLog(actor=actor[:80], action=action[:40], target=target[:80], details=details, ip=ip[:64]))


async def user_by_email(session: AsyncSession, email: str) -> User | None:
    return (await session.execute(select(User).where(User.email == email))).scalars().first()


# ---- two-step codes (RFC 6238 TOTP, 30 s, 6 digits) -----------------------------------
def totp_new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _totp(secret: str, step: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    digest = hmac.new(key, step.to_bytes(8, "big"), hashlib.sha1).digest()
    o = digest[-1] & 0x0F
    return f"{(int.from_bytes(digest[o:o + 4], 'big') & 0x7FFFFFFF) % 1_000_000:06d}"


def totp_check(secret: str, code: str, last_step: int | None, now: float | None = None) -> int | None:
    """The time step the code belongs to (one step of clock drift either way), or None. A step at or before
    `last_step` is refused, so each code works once."""
    code = re.sub(r"\s", "", code or "")
    if not re.fullmatch(r"\d{6}", code):
        return None
    t = int((now if now is not None else time.time()) // 30)
    for step in (t - 1, t, t + 1):
        if (last_step is None or step > last_step) and hmac.compare_digest(_totp(secret, step), code):
            return step
    return None


async def consume_totp_step(session: AsyncSession, user: User, step: int) -> bool:
    """Spend a two-step code for good: one conditional UPDATE, committed at once, so two requests racing with the
    same code can't both pass (the second finds totp_last_step already at that step)."""
    from sqlalchemy import or_
    from sqlalchemy.orm.attributes import set_committed_value

    res = await session.execute(
        update(User).where(User.id == user.id, User.totp_enabled.is_(True),
                           or_(User.totp_last_step.is_(None), User.totp_last_step < step))
        .values(totp_last_step=step).execution_options(synchronize_session=False))
    if res.rowcount != 1:
        return False
    await session.commit()
    set_committed_value(user, "totp_last_step", step)
    return True


def totp_uri(secret: str, email: str) -> str:
    from urllib.parse import quote

    return f"otpauth://totp/Alpha%20Scanner:{quote(email)}?secret={secret}&issuer=Alpha%20Scanner&digits=6&period=30"


def qr_data_uri(text: str) -> str:
    import segno

    return segno.make(text, error="m").svg_data_uri(scale=5, border=2, dark="#000000", light="#ffffff")


# ---- password reset ---------------------------------------------------------------------
async def new_reset_link(session: AsyncSession, user: User, by: str = "user") -> str:
    from app.models import PasswordReset

    s = get_settings()
    token = secrets.token_urlsafe(32)
    session.add(PasswordReset(token_hash=_token_hash(token), user_id=user.id, created_by=by,
                              expires_at=_now() + timedelta(minutes=s.password_reset_minutes)))
    return f"{s.site_url.rstrip('/')}/reset?token={token}"


async def use_reset_token(session: AsyncSession, token: str) -> User | None:
    from app.models import PasswordReset

    now = _now()
    result = await session.execute(
        update(PasswordReset)
        .where(PasswordReset.token_hash == _token_hash(token or ""),
               PasswordReset.used_at.is_(None), PasswordReset.expires_at >= now)
        .values(used_at=now)
        .returning(PasswordReset.user_id)
    )
    user_id = result.scalar_one_or_none()
    return await session.get(User, user_id) if user_id is not None else None


async def send_email(to: str, subject: str, html: str) -> bool:
    import httpx

    s = get_settings()
    if not s.resend_api_key:
        return False
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post("https://api.resend.com/emails", headers={"Authorization": f"Bearer {s.resend_api_key}"},
                             json={"from": s.email_from, "to": [to], "subject": subject, "html": html})
        return r.status_code < 300
    except Exception:
        return False


def lock_withdrawals(user: User) -> None:
    user.withdraw_locked_until = _now() + timedelta(hours=get_settings().withdraw_lock_hours)


def withdraw_lock_left(user: User) -> float:
    """Hours until withdrawals open again (0 = open)."""
    if not user.withdraw_locked_until:
        return 0.0
    return max((_as_utc(user.withdraw_locked_until) - _now()).total_seconds() / 3600, 0.0)


# ---- performance of one account ---------------------------------------------------------
async def account_stats(session: AsyncSession, account: str, mode: str, days: int = 30) -> dict[str, Any]:
    """Closed-trade statistics and P&L per day (UTC) for the last `days` days."""
    from app.models import LivePosition

    rows = (await session.execute(select(LivePosition).where(
        LivePosition.account == account, LivePosition.mode == mode, LivePosition.status == "closed")
    )).scalars().all()
    pnls = [r.pnl_usd or 0.0 for r in rows]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    cost = sum(r.cost_usd or 0 for r in rows)
    best = max(rows, key=lambda r: r.pnl_usd or 0, default=None)
    worst = min(rows, key=lambda r: r.pnl_usd or 0, default=None)
    since = (_now() - timedelta(days=days - 1)).date()
    daily: dict[str, dict[str, float]] = {}
    for i in range(days):
        d = since + timedelta(days=i)
        daily[d.isoformat()] = {"pnl": 0.0, "trades": 0}
    for r in rows:
        if r.closed_at:
            k = _as_utc(r.closed_at).date().isoformat()
            if k in daily:
                daily[k]["pnl"] += r.pnl_usd or 0
                daily[k]["trades"] += 1

    def pick(r):
        return {"symbol": r.symbol, "pnl_usd": r.pnl_usd, "pct": (r.pnl_usd or 0) / r.cost_usd * 100
                if r.cost_usd else None} if r else None
    return {
        "trades": len(rows), "wins": len(wins), "losses": len(losses),
        "win_rate": len(wins) / len(rows) * 100 if rows else None,
        "total_pnl": sum(pnls), "roi_pct": sum(pnls) / cost * 100 if cost else None,
        "avg_win": sum(wins) / len(wins) if wins else None, "avg_loss": sum(losses) / len(losses) if losses else None,
        "best": pick(best), "worst": pick(worst),
        "daily": [{"day": k, "pnl": round(v["pnl"], 2), "trades": int(v["trades"])} for k, v in daily.items()],
    }


async def link_telegram(session: AsyncSession, code: str, chat_id: str | int) -> User | None:
    """Bot side of the /start link_<code> deep link."""
    u = (await session.execute(select(User).where(User.tg_link_hash == _token_hash(code)))).scalars().first()
    if u is None or not u.tg_link_expires or _as_utc(u.tg_link_expires) < _now() or u.status == "blocked":
        return None
    u.tg_chat_id, u.tg_link_hash, u.tg_link_expires = str(chat_id), None, None
    return u
