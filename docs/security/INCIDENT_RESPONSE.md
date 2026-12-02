# Incident response

Goal: stop losses first, keep evidence, then recover. The operator (owner) decides every step that moves funds.

## Severity
- **SEV-1**: funds moving without authorization, a key exposed, an admin account taken over.
- **SEV-2**: a user account taken over, trading engine misbehaving (double buys, limits ignored), data leak.
- **SEV-3**: DoS, failed jobs, suspicious but contained activity.

## First 15 minutes (SEV-1 / SEV-2)
1. **Stop new trades**: Telegram `/live off` (owner chat) or `POST /api/live/pause {"paused": true}` from the admin
   page. Sells keep working.
2. **Stop the signer if keys may be exposed**: `docker compose stop worker` (no process signs trades then). Stop the
   API too if withdrawals are being abused: `docker compose stop api` (the dashboard goes down).
3. **Contain accounts**: block the affected users on /accounts (ends their sessions, pauses their account). Reset an
   account's 2FA from the admin page if the device is lost (locks withdrawals 24 h).
4. **Preserve evidence** before changing anything: `docker compose logs --since 24h api worker > incident.log`,
   a database backup (`deploy/backup/backup.sh`), and `audit_log` / `withdrawals` rows:
   `SELECT * FROM audit_log WHERE created_at > now() - interval '48 hours' ORDER BY id;`
   `SELECT * FROM withdrawals ORDER BY id DESC LIMIT 100;`
5. Tell affected users once facts are known.

## Key compromise
- A trading wallet key exposed: create a new wallet (new account on /accounts), move funds with the owner's approval
  (a manual, signed transfer by the owner), disable the old account. Never reuse the key.
- `LIVE_KEY_ENCRYPTION_KEY` exposed together with a database copy: treat **every** page-made wallet key and TOTP secret
  as exposed: rotate all those wallets (owner-approved fund moves), then generate a new Fernet key and re-encrypt.
- `ETH_PRIVATE_KEY` exposed: set `ETH_TRADER_MODE=off`, move funds, revoke router approvals (from a safe wallet tool).
- Telegram bot token exposed: revoke it in BotFather, set the new one, restart.

## Withdrawals in `unknown`
A row with status `unknown` / `sent` means the transaction may still land. Check its signature on Solscan. The next
withdrawal request settles it automatically (confirmed / failed / expired). Never resend by hand while it can land.

## Double trade suspected
Check `live_positions` and the wallet's history (Solscan). The engine is at-most-once since SEC-06; two workers are
refused by the `lease:live-trader` row (`SELECT * FROM tracker_cursors WHERE key LIKE 'lease:%';`).

## Recovery and follow-up
- Rotate what was exposed (see above; production credential rotation needs the owner).
- Write a short post-incident note: timeline, root cause, fix, test added.
- Add the regression test to `tests/test_security.py` and a row to REMEDIATION_TRACKER.md.
