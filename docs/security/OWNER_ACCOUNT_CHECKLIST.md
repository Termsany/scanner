# Owner checklist for the release `8be7eff`

Do this **before** the deploy. After the deploy, every admin endpoint refuses a session without a second factor
(`ADMIN_REQUIRE_2FA=true`).

## 1. Admin two-step codes (TOTP)
- [ ] Sign in to the admin account on production, then open the account menu → **Two-step codes** → scan the QR
      code with an authenticator app → enter a code to confirm.
- [ ] Add the **same** QR code to a second device (a second phone or a password manager with TOTP) while it is on
      screen. That second device is the main recovery path (see §3).
- [ ] Sign out and back in: the code prompt appears and works.

## 2. Passkey (second way in)
- [ ] Account menu → **Passkeys** → add one on a device that is **not** the TOTP phone. Use a laptop's platform
      key or a hardware key.
- [ ] Sign out, then sign in with the passkey alone. It must work.
- [ ] Optional: a second passkey (a hardware key kept offline).

## 3. Recovery codes: only **after** the deploy of `8be7eff`
Production today (f681301) has no recovery codes, so this cannot be done before the deploy. Right after the deploy
(runbook Block 4b): Account menu → **Two-step codes** → **Recovery codes** → make a set of 10, shown once, and
store it offline (not on the TOTP phone). Each code works once, at admin sign-in or to turn two-step codes off. A
new set replaces the old one. Until then, and as the fallback afterwards, recovery depends on three things:

1. **A second TOTP device** (§1) and **a passkey** (§2). Any one of the three is enough to sign in.
2. **Shell recovery** on the server, when every factor is lost:
   `docker compose exec api python -m app.admin_tools reset-2fa <admin email>`. Then sign in with the password
   and enrol again. This needs root on the VPS (SSH key), so keep that access working and backed up.
3. Write down where each factor lives (which phone, which key, which password manager entry). **Never** write down
   the TOTP secret or a password in plain text.

Recovery codes arrived in PR #6 (in `8be7eff`): hashed at rest, shown once, each usable once (RECOVERY_CODES.md).

## 4. Telegram owner
- [ ] Check `TELEGRAM_CHAT_ID` in `backend/.env`. Look at its **sign** only; do not paste the value anywhere.
  - **No leading `-`** (a private chat with the bot): nothing to do.
  - **Leading `-`** (a group or channel): set `TELEGRAM_OWNER_USER_IDS=["<your numeric Telegram user id>"]`. To find
    your id, message `@userinfobot` from your own account. Otherwise Sell, `/live` and the other owner commands from
    that group are refused after the deploy (SEC-09: a group member must not control trading).
- [ ] After the deploy: `/live` from the owner chat answers. From another account or chat it is refused.

## 5. Also before the deploy
- [ ] **Trading state** (runbook Block 1b): pause buys (`/live off`); decide for every open **live** position
      whether to close it while still live or hold it unmanaged through the dry stage; no queued manual sell; no
      withdrawal in flight; tell users that withdrawals pause during the dry stage.
- [ ] **ETH trader:** it will be set to `off` for the dry deployment. Know whether it is `live` today (check the
      setting's **name and mode** only), and if so, its open positions follow the same rule.
- [ ] **`BACKUP_PASSPHRASE`:** you hold a copy **off the server** (password manager). Without it, no backup can
      be opened.
- [ ] **Old key copies:** `backend/.env.bak-*` files on the server hold older keys. Decide whether to move them
      out of the app directory. That is a server change, with its own approval.
- [ ] **Wallet keys:** do not set `LIVE_KEY_ENCRYPTION_KEYS` or `LIVE_KEY_ENCRYPTION_KEY_ID`, and do not run
      `rotate-keys --apply`, in this release.
