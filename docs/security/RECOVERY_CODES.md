# Two-step recovery codes

**Status:** prepared on `security/recovery-codes`. It has not been deployed.

**Before this change,** an admin who lost the authenticator phone could recover only from the server shell
(`python -m app.admin_tools reset-2fa <email>`). Recovery codes give the account owner a way back without shell
access, and they are as strong as the second factor they replace.

## Properties

| Requirement | How |
|---|---|
| Cryptographically secure | `secrets.choice`, 16 characters from a 32-letter alphabet without look-alikes: 80 bits each, shown as `XXXX-XXXX-XXXX-XXXX`. 10 per set (`RECOVERY_CODE_COUNT`). |
| Only hashes stored | `recovery_codes.code_hash` = SHA-256 of `"<user id>:<code>"`, which binds each hash to its account. 80 random bits make an offline search hopeless, so no slow KDF is needed. Codes never appear in logs, the audit log or any later answer. |
| Shown once | Only `POST /api/me/recovery-codes` returns them, with `Cache-Control: no-store`. `GET` returns counts only. |
| Single use, atomic | `UPDATE recovery_codes SET used_at=… WHERE user_id=? AND code_hash=? AND used_at IS NULL`, committed at once. Of any number of concurrent requests with one code, exactly one passes (test with 12 at once). |
| Regeneration needs recent auth and MFA | All four are required: two-step codes on; the current session signed in with a second factor no more than `RECOVERY_RECENT_AUTH_MINUTES` ago (15); the password; a fresh authenticator code. A recovery code cannot make new recovery codes. |
| Regeneration invalidates old codes | The old set is deleted in the same transaction that writes the new one, under the user row lock. |
| Rate limits | Wrong recovery codes: `rc:<user>` counter, 8 per 15 minutes, plus the IP counter (shared limiter, Redis, fail closed). New sets: `rcgen:<user>`, 8 per 15 minutes. Password and authenticator checks keep their own counters. |
| Audit and alerts | Audit events: `recovery_codes_generated`, `recovery_codes_refused`, `recovery_code_used` (with the count left), `recovery_code_failed`, and `login` / `2fa_disabled` marked `recovery_code`. The operator is told on Telegram about every new set and every use. |

## Where a recovery code is accepted

Only in two places:
1. **Admin sign-in**, in place of the authenticator code (`/api/me/login`, `recovery_code`). The session counts
   as signed in with a second factor.
2. **Turning two-step codes off** (`/api/me/2fa/disable`, password plus `recovery_code`). This is the lost-phone
   path.

**Nowhere else.** Key reveal, withdrawal addresses, the allowlist, new recovery codes and other sensitive actions
still need the authenticator.

## Account recovery (lost phone)

1. Sign in with the password and a recovery code.
2. Account menu → Two-step codes → turn off with the password and another recovery code. This also:
   - deletes the remaining codes;
   - locks withdrawals for `WITHDRAW_LOCK_HOURS`, as with every 2FA removal;
   - closes admin pages until a new authenticator is on (`ADMIN_REQUIRE_2FA`).
3. Turn two-step codes on with the new phone, then make a new set of recovery codes.

**Every other way of turning two-step codes off also deletes the set:**
- the admin "Reset 2FA" on a user;
- `admin_tools reset-2fa`.

## Migration and rollback

- **Migration:** one new table, `recovery_codes`, created by the API at start (`create_all`). No existing table
  or column changes. No backfill: users have no codes until they make a set.
- **Rollback:** the old code ignores the table. The codes stop working, and the shell reset remains.

## Tests

`backend/tests/test_recovery_codes.py` covers:
- format and uniqueness;
- hashes only: none of the codes in the database or the audit log;
- the regeneration guards: no 2FA, a session without MFA, an MFA session that is not recent, a wrong password, a
  wrong code, a recovery code used as the code;
- old codes invalidated;
- sign-in, with replay and a wrong password spending nothing;
- the rate limit;
- concurrent use (exactly one winner);
- binding to the account;
- the end-to-end lost-phone recovery;
- the admin and shell resets deleting the set.
