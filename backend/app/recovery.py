"""Two-step recovery codes: single-use codes that stand in for the authenticator app when the phone is lost.

- Made with `secrets` (CSPRNG): 16 characters from a 32-letter alphabet without look-alikes (80 bits each),
  shown as XXXX-XXXX-XXXX-XXXX.
- Only SHA-256("<user id>:<code>") is stored. The code is returned once, by the call that makes the set, and is
  never logged. 80 random bits make an offline search of the hashes hopeless, so a slow KDF is not needed.
- Spending one is a single conditional UPDATE (... WHERE used_at IS NULL), committed at once: two requests racing
  with the same code cannot both pass, and a used code never works again.
- A new set deletes the old one (old codes stop working at once). Turning two-step codes off, by the user, an admin
  or `admin_tools reset-2fa`, deletes the set too.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from datetime import datetime, timezone

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import RecoveryCode

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"      # 32 letters: no I, O, 0, 1
LENGTH = 16
_CLEAN = re.compile(r"[\s\-]")


def new_code() -> str:
    raw = "".join(secrets.choice(ALPHABET) for _ in range(LENGTH))
    return "-".join(raw[i:i + 4] for i in range(0, LENGTH, 4))


def normalize(code: str | None) -> str | None:
    """Upper case, spaces and dashes removed; None when it cannot be a recovery code."""
    c = _CLEAN.sub("", code or "").upper()
    if len(c) != LENGTH or any(ch not in ALPHABET for ch in c):
        return None
    return c


def code_hash(user_id: int, code: str | None) -> str | None:
    c = normalize(code)
    return hashlib.sha256(f"{user_id}:{c}".encode()).hexdigest() if c else None


async def replace_codes(session: AsyncSession, user_id: int, count: int) -> list[str]:
    """A fresh set for this user; the old set is deleted in the same transaction (the caller commits)."""
    await session.execute(delete(RecoveryCode).where(RecoveryCode.user_id == user_id))
    codes: list[str] = []
    seen: set[str] = set()
    while len(codes) < count:
        c = new_code()
        h = code_hash(user_id, c)
        if h in seen:                                    # 2^-80: never, but a duplicate would break the set
            continue
        seen.add(h)
        codes.append(c)
        session.add(RecoveryCode(user_id=user_id, code_hash=h))
    await session.flush()
    return codes


async def delete_codes(session: AsyncSession, user_id: int) -> None:
    await session.execute(delete(RecoveryCode).where(RecoveryCode.user_id == user_id))


async def consume(session: AsyncSession, user_id: int, code: str | None, ip: str = "") -> bool:
    """Spend one code for good. True only for the one request whose UPDATE flipped used_at; committed at once."""
    h = code_hash(user_id, code)
    if h is None:
        return False
    res = await session.execute(
        update(RecoveryCode)
        .where(RecoveryCode.user_id == user_id, RecoveryCode.code_hash == h, RecoveryCode.used_at.is_(None))
        .values(used_at=datetime.now(timezone.utc), used_ip=(ip or "")[:64])
        .execution_options(synchronize_session=False))
    if res.rowcount != 1:
        return False
    await session.commit()
    return True


async def status(session: AsyncSession, user_id: int) -> dict[str, object]:
    total, left, made = (await session.execute(
        select(func.count(RecoveryCode.id),
               func.count(RecoveryCode.id).filter(RecoveryCode.used_at.is_(None)),
               func.max(RecoveryCode.created_at))
        .where(RecoveryCode.user_id == user_id))).one()
    return {"total": int(total or 0), "remaining": int(left or 0),
            "created_at": made.isoformat() if made else None}
