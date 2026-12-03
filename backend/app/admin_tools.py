"""Operator tools from the server shell (inside the api container):

    docker compose exec api python -m app.admin_tools reset-2fa <admin email>
        Turns off the admin's two-step codes (phone lost); sign in with email + password, then turn them on again.

    docker compose exec api python -m app.admin_tools rotate-keys [--apply]
        Re-encrypts every stored wallet key and two-step secret with LIVE_KEY_ENCRYPTION_KEY_ID. Without --apply it
        only counts what would change. Back up the database first and keep the old key configured until done.
"""

from __future__ import annotations

import asyncio
import sys


async def _reset_2fa(email: str) -> int:
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import User
    from app.users import audit, end_all_sessions

    async with SessionLocal() as s:
        u = (await s.execute(select(User).where(User.email == email.strip().lower(), User.role == "admin"))
             ).scalars().first()
        if u is None:
            print(f"no admin with email {email}")
            return 1
        u.totp_enabled, u.totp_secret_enc, u.totp_last_step = False, None, None
        from app.recovery import delete_codes

        await delete_codes(s, u.id)                  # the recovery codes backed up the old authenticator
        await end_all_sessions(s, u.id)
        await audit(s, "shell", "admin_2fa_reset", u.email)
        await s.commit()
    print(f"two-step codes and recovery codes turned off for {email}; every session signed out")
    return 0


async def rotate_keys(apply: bool = False, session_factory=None) -> dict[str, int]:
    """Re-encrypt stored secrets under the current key id, in one transaction (all or nothing). Each new value is
    decrypted back before anything is written. Prints counts only, never a secret."""
    from sqlalchemy import select

    from app.accounts import reencrypt
    from app.config import get_settings
    from app.models import TradingAccount, User
    from app.users import audit

    if session_factory is None:
        from app.db import SessionLocal as session_factory
    s = get_settings()
    counts = {"wallet_keys": 0, "two_step_secrets": 0, "already_current": 0}
    async with session_factory() as ses:
        for a in (await ses.execute(select(TradingAccount).where(TradingAccount.key_enc.is_not(None))
                                    .with_for_update())).scalars():
            new = reencrypt(s, a.key_enc)
            if new is None:
                counts["already_current"] += 1
            else:
                counts["wallet_keys"] += 1
                a.key_enc = new
        for u in (await ses.execute(select(User).where(User.totp_secret_enc.is_not(None))
                                    .with_for_update())).scalars():
            new = reencrypt(s, u.totp_secret_enc)
            if new is None:
                counts["already_current"] += 1
            else:
                counts["two_step_secrets"] += 1
                u.totp_secret_enc = new
        if apply:
            await audit(ses, "shell", "keys_rotated", s.live_key_encryption_key_id, dict(counts))
            await ses.commit()
        else:
            await ses.rollback()
    print(("re-encrypted" if apply else "would re-encrypt (dry run, nothing written)") + f": {counts}")
    return counts


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "reset-2fa":
        return asyncio.run(_reset_2fa(sys.argv[2]))
    if len(sys.argv) in (2, 3) and sys.argv[1] == "rotate-keys":
        asyncio.run(rotate_keys(apply=sys.argv[2:] == ["--apply"]))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
