# Owner approval packet: release `8be7eff`

**Release SHA: `8be7eff22e88659b0e486f173041d5d706c3ac3a`** (`main`; main CI run 47163460791: backend, frontend,
compose-smoke green). **Fallback: `9e82392`.** Its Redis limitation: no authentication, and every container on
the compose network reaches every key.

**Status:**
- Nothing has been deployed.
- Nothing has run on the VPS.
- No production database has been read.

Each step below waits for the owner's explicit **yes**, one at a time. The commands are in
PRODUCTION_RELEASE_RUNBOOK.md, and this page says what each step does and touches.

## Next approval: step A, then step B

### A. Owner checklist (approval 2; the owner, in the app; no server access)

OWNER_ACCOUNT_CHECKLIST.md §1, §2, §4, §5:

- [ ] Admin two-step codes enrolled on production, with the same QR on a second device.
- [ ] A passkey on a device that is not the TOTP phone. Signing in with it alone works.
- [ ] Telegram: `TELEGRAM_OWNER_USER_IDS` is set if the owner chat is a group (check the sign of `TELEGRAM_CHAT_ID`
      only).
- [ ] `BACKUP_PASSPHRASE`: a copy **off the server**.
- [ ] Know whether `ETH_TRADER_MODE` is `live` today (read the name and mode only).

**Not part of A:**
- **Recovery codes:** f681301 has none. They are made right after the deploy (Block 4b).
- **Trading state:** that is Block 1b.

### B. Block 1: backup, restore verification, R2 (approval 3)

**Where:** on the VPS as root, in the app directory, at the code production runs today (f681301).
`deploy/backup/backup.sh` and `restore_test.sh` exist there and are unchanged up to `8be7eff`.

| Step | What it does | Touches |
|---|---|---|
| 1. `git rev-parse HEAD`, `git status --short` | Records the rollback point (expected `f681301…`). | reads the checkout |
| 2. `systemctl start alpha-backup` | A fresh encrypted backup: `pg_dump` + `backend/.env`. It uploads to R2 if configured. | writes `/var/backups/alpha-scanner`; R2 upload; reads production (`pg_dump`) |
| 3. `cat /var/lib/alpha-watchdog/backup.json`, `ls -lht …` | Confirms the new file is the newest. | reads |
| 4. `bash deploy/backup/restore_test.sh` | Decrypts the backup, restores it into a **throwaway** container and compares row counts with the live database. | reads production row counts; a temporary container, removed after |
| 5. `rclone lsl r2:…/daily` | Confirms the same file is off-site. | reads R2 (keys from `/etc/alpha-backup.env`) |

**GO for the next step only if all of these hold:**
- the backup printed `backup ok`, with `r2=true` (or R2 is knowingly not configured);
- `restore_test.sh` ends with matching row counts;
- the newest R2 object has the same name and size as the local file;
- the owner confirms the off-server passphrase copy.

**Stop if any of these happen:**
- the backup fails;
- the counts differ;
- R2 is missing the file;
- the passphrase copy is unknown.

Nothing has been changed at that point, so stopping costs nothing.

**Not in B:**
- no code change;
- no `.env` change;
- no container restart;
- no change to trading.

## After B (each one is its own later approval)

| # | Step | Note |
|---|---|---|
| 3b | Block 1b: pause buys; read open live positions, queued sells and withdrawals | A dry engine never trades **live** positions: close them while live, or hold them unmanaged knowingly. No withdrawal in flight. Users cannot withdraw during dry. |
| 4 | Blocks 2–4: `LIVE_MODE=dry`, `ETH_TRADER_MODE=off`, `git merge --ff-only 8be7eff…`, `make_secrets.sh`, recreate the services (postgres included, seconds), nginx, smoke test | Solana: every send refuses in dry (`_may_send`). EVM: off. |
| 4b | Recovery codes (the owner, in the app) | A set of 10, stored offline. |
| 5 | Post-deploy read queries | DEPLOYMENT_CHECKLIST.md |
| 6–7 | Live canary, then the users' accounts | real money; later |

**Not in this release, at any step:**
- `LIVE_QUOTE_CHECK=enforce`;
- `rotate-keys --apply`;
- the research worker.
