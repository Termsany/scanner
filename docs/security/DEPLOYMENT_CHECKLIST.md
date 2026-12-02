# Deployment checklist (security release)

Nothing here has been deployed. Each step on the VPS needs the owner's explicit OK. Live trading bots run on real
money: deploy outside busy market hours and watch the first minutes.

## Before merging
- [ ] Review PR `development-v2` → `main` (diff, SECURITY_AUDIT.md, TEST_REPORT.md).
- [ ] CI green (backend tests, pip-audit, bandit, npm audit, frontend build).
- [x] Behavior change SEC-15 accepted by the owner (2026-12-02): keep `ETH_REQUIRE_KNOWN_SECURITY=true`.

## Configuration (`backend/.env` on the server; never commit it)
- [ ] `REDIS_URL` points at the compose Redis (compose sets `redis://redis:6379/0` for api and worker). With it set,
      Redis down means sign-in and money endpoints answer 503: keep Redis running (it already has a healthcheck).
- [ ] If `TELEGRAM_CHAT_ID` is a **group or channel** (starts with `-`), set
      `TELEGRAM_OWNER_USER_IDS=["<your numeric Telegram user id>"]`, otherwise Sell / `/live` from that chat are refused.
      A private chat with the bot needs nothing.
- [ ] Optional overrides (defaults are safe): `TRUSTED_PROXIES`, `RISK_MAX_TRADE_USD`, `RISK_MAX_SLIPPAGE_BPS`,
      `RISK_MAX_WITHDRAW_SOL`, `ETH_ROUTER_ALLOWLIST`, `ETH_USD_SANE_MIN/MAX`, `RATE_LIMIT_FAIL_CLOSED`.
- [ ] If the ETH trader runs live: confirm KyberSwap's router on Ethereum is
      `0x6131B5fae19EA4f9D964eAc0408E4408b66337b5` (or set `ETH_ROUTER_ALLOWLIST`), else every ETH trade is refused
      (safe failure, logged).
- [ ] `POSTGRES_PASSWORD` set in the compose `.env`. If the database was created with the fallback `alpha`, change it
      in Postgres first (`ALTER USER alpha PASSWORD '...'`), then in `.env`, then restart api and worker. Not required
      for this release.

## Database
- [ ] No manual migration: on start the API creates the new table `withdrawals` (with the partial unique index
      `uq_withdrawals_inflight`). Additive only; nothing is altered or dropped.
- [ ] Back up first: `deploy/backup/backup.sh`.
- [ ] After start, check no account already holds a non-finite limit (SEC-01 could have been used before the fix):
      `SELECT name, size_usd, max_open_usd, max_daily_loss_usd FROM trading_accounts WHERE size_usd::text IN ('NaN','Infinity','-Infinity') OR max_open_usd::text IN ('NaN','Infinity','-Infinity') OR max_daily_loss_usd::text IN ('NaN','Infinity','-Infinity');`
      The engine now skips buys for such accounts; fix the values on /accounts.

## Deploy (owner runs, or approves each step)
1. [ ] `git fetch && git checkout main && git pull` (after the PR is merged).
2. [ ] `docker compose build api worker dashboard` (new cryptography wheel, CSP headers).
3. [ ] Stop the worker cleanly first (`docker compose stop worker`): it hands back the trading lease, so the new worker
       trades at once. A hard kill means the new worker waits until the lease expires (≤ 120 s): expected, not a bug.
4. [ ] `docker compose up -d api` → wait healthy → `docker compose up -d worker dashboard`.
5. [ ] nginx: copy `deploy/nginx/alpha-scanner.conf`, keep the certbot TLS lines, `nginx -t`, `systemctl reload nginx`.

## After deploy
- [ ] Worker log: `live: trading lease taken`, engines started, heartbeat fresh (watchdog quiet).
- [ ] Sign in (user and admin); wrong password 8× → 429; the dashboard loads with no CSP errors in the console
      (token images, charts, WebSocket live feed).
- [ ] `/me`: "Show key" disabled without 2FA and during the reset lock.
- [ ] A small test withdrawal on an operator-owned account (optional, owner's choice): status `confirmed`, row in
      `withdrawals`.
- [ ] Telegram: `/live` from the owner chat answers; from another chat refused.
