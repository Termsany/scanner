# Production release assessment: f681301 (deployed) → `<RELEASE>`

> **The release commit is the merge commit of PR #4** (the Redis fix, head 88cba42) into `main`. It is **not**
> 7dc3f27: 7dc3f27's Redis setting refuses the api and worker. `<RELEASE>` is filled in once the owner approves and
> PR #4 is merged. Everything below about 7dc3f27 also holds for `<RELEASE>`, which adds only the Redis fix and the
> compose-smoke CI job.
>
> Companion documents:
> - PRODUCTION_RELEASE_RUNBOOK.md: the exact commands;
> - OWNER_ACCOUNT_CHECKLIST.md;
> - REDIS_AUTH_PLAN.md: the residual risk of unauthenticated Redis, and the plan to add a password.

**Status: assessment only. Nothing has been deployed.** Each server step needs the owner's explicit approval (the
list at the end). The step-by-step deploy procedure stays in DEPLOYMENT_CHECKLIST.md, and the fixes stay in
ROLLBACK_PLAN.md. This page covers what this particular release changes, and what can go wrong during the canary.

## What is in the release

f681301 is an ancestor of 7dc3f27. The release adds 23 non-merge commits, plus 2 merge commits:

| Merge | Content |
|---|---|
| eca0fde | PR #2, the security audit (SEC-01..SEC-29). It includes H1 (b662b73): swaps are bound to the quote's minimum output and to the coin's own market. |
| 7dc3f27 | PR #3, the independent quote check (SEC-30): `shadow` by default, exits kept available. |

**Size:** 55 files, +7,283 / −265.
- About 31 % is backend code, 22 % tests and 16 % docs.
- The frontend changes are the admin 2FA prompt, the withdrawal allowlist card and CSP headers.

## Database

**No manual migration.** At start, the API's `create_all` and its additive-column step do the following:

- create `withdrawals`, with the partial unique index `uq_withdrawals_inflight`;
- create `withdraw_addresses`, with the unique `(user_id, address)`;
- add the nullable columns `users.withdraw_allowlist_on` and `user_sessions.mfa`.

Nothing is altered or dropped, so old code still runs on the new schema (rollback needs no data step).

**After the deploy:** run the non-finite-limits check from DEPLOYMENT_CHECKLIST.md. It is a read query on
production, so it needs approval.

## Environment and configuration

Every new setting has a safe default, so **no `.env` change is required**. These defaults still change behaviour:

| Setting (default) | Effect on deploy | Action |
|---|---|---|
| `ADMIN_REQUIRE_2FA=true` | Admin endpoints refuse sessions that have no second factor. | **Enrol admin 2FA and a passkey before the deploy.** |
| `RATE_LIMIT_FAIL_CLOSED=true` | Redis down means sign-in and money endpoints answer 503. | Redis must be reachable (see the Redis risk below). |
| `TELEGRAM_OWNER_USER_IDS=[]` | Owner commands from a **group** chat are refused. | Set it if `TELEGRAM_CHAT_ID` starts with `-`. |
| `TRUSTED_PROXIES` (loopback and private ranges) | Covers nginx → Docker gateway (172.16/12). | None. |
| `LIVE_TX_*`, `PUMPPORTAL_FEE_MAX_PCT=1.0` | Every swap is validated before signing (SEC-22, H1). | Canary (below). |
| `LIVE_QUOTE_CHECK=shadow` | Logs verdicts only and never blocks. It adds up to 30 DexScreener and 30 RPC calls a minute per worker (one per Jupiter trade). | **Do not switch to `enforce` in this release.** |
| `ETH_REQUIRE_KNOWN_SECURITY=true`, `ETH_ROUTER_ALLOWLIST` | The ETH trader refuses more coins and other routers. | Already accepted (SEC-15); check the router if ETH runs live. |
| `LIVE_KEY_ENCRYPTION_KEYS` / `_KEY_ID` | Not needed: the existing `LIVE_KEY_ENCRYPTION_KEY` stays as `v1`. | **Do not set them, and do not run `rotate-keys --apply`.** |

## Infrastructure

| Change | Risk | Check |
|---|---|---|
| `docker-compose.yml`: api, worker and dashboard get `cap_drop: [ALL]` and `no-new-privileges`. | A process that needs a capability fails at start. | CI job `compose-smoke` (intelligence branch) starts api and worker hardened. |
| **Redis `--protected-mode yes` with no password (in 7dc3f27).** | **Confirmed deploy blocker.** CI `compose-smoke` (run 47119141245) got `DENIED Redis is running in protected mode` from another container, and the api's Redis call failed. Deploying 7dc3f27 as it is would make sign-in and the money endpoints answer 503 for everyone. | **Fixed on branch `fix/redis-protected-mode`** (protected mode off, as production runs today; Redis still publishes no port), with `compose-smoke` added to main's CI. Verified in CI run 47121460629: protected-mode no, `PONG` from another container, api → Redis `True`, api and worker running with `cap_drop [ALL]` and 0 restarts. **It must be merged into `main` before any deploy.** The deploy target then becomes that merge commit, not 7dc3f27. |
| `backend/requirements.txt`: cryptography 42–46 → 50, pytest 9. | A new wheel. | The image must be rebuilt (`docker compose build`). |
| `deploy/nginx/alpha-scanner.conf`: `/api/` limited to 20 r/s (burst 40), WebSocket ≤ 20 per IP, `X-Forwarded-For` overwritten, more auth paths rate-limited, `server_tokens off`. | Several users behind one NAT, polling every 3 s, could hit 20 r/s. | Watch for 429s in the nginx log after the reload. Keep the certbot TLS lines when copying. |

## Backup verification (before the deploy, needs approval: server read and run)

1. **Newest backup.** Confirm it is less than 24 hours old. The read-only inspection of 2026-12-03 found daily
   backups present.
2. **Fresh backup.** Take one right before the deploy: `bash deploy/backup/backup.sh`.
3. **Restore test on that backup.** Run `bash deploy/backup/restore_test.sh`. It restores into a throwaway
   container and compares row counts. The monthly timer last ran on 2026-12-01, so it does not cover the fresh
   backup.
4. **Off-site copy.** Check that the copy on R2 exists (`daily/alpha-<date>.tar.gz.enc`), if R2 is configured.
5. **Rollback point.** Record `git rev-parse HEAD` on the server (expected `f681301`).

The backups contain `backend/.env` (wallet keys). They never go to staging.

## Rollback

ROLLBACK_PLAN.md applies unchanged. The previous commit is **f681301**.

**Before rolling back, settle these first:**
- **Withdrawals:** any `withdrawals` row in `pending`, `sent` or `unknown`.
- **Trading lease:** stop the worker cleanly, so it hands back the trading lease.

**Release-specific quick fixes:**
- **Quote check:** `LIVE_QUOTE_CHECK=off` switches it off without a rollback. In `shadow` it cannot block anyway.
- **Unexpected H1 refusals:** they show as `transaction refused: … minimum`. Pause trading (`/live off`) and
  review. Do not loosen anything without understanding it.

## Canary risks (live trading)

1. **The dry-mode canary does not exercise the new Jupiter checks (M1).** Dry mode returns before `_send`. So the
   tx guard, H1, the simulation check and the quote check run on Jupiter swaps **only in live mode**.
   - Plan the canary as DEPLOYMENT_CHECKLIST.md describes: dry for 24–48 h (PumpPortal and the local curve path),
     then **one operator-owned account, small size, live, 24 h**, then the users.
2. **False refusals mean missed trades, not lost funds.** Expected refusals: a PumpPortal wrapper program, a
   priority fee above 0.01 SOL, a route missing `otherAmountThreshold`. Refused exits are the costly case:
   - with PR #3 a refused Jupiter sell falls back to PumpPortal;
   - but a guard (H1) refusal of a sell is still a refusal;
   - watch `transaction refused` on **sells** first.
3. **Shadow quote-check noise:** in the logs, `quote check shadow sell … [below]` against fresh reserves is worth
   a look. `[insufficient]` just means no evidence. Review a week of these before discussing `enforce`.
4. **Extra provider load:** the shadow check calls DexScreener and the RPC on each Jupiter trade, from the same IP
   as the scanner. At current volumes this is small. Watch for 429 storms.
5. **Admin lock-out:** if 2FA was not enrolled before the deploy, the admin pages refuse. Recovery is
   `python -m app.admin_tools reset-2fa`.
6. **Deploy timing:** real money is involved. Deploy outside busy market hours, stop the worker cleanly, and watch
   the first 10 minutes.

## Approvals needed (each separately)

| # | Step | Touches |
|---|---|---|
| 1 | Open and merge the PR `fix/redis-protected-mode` → `main` (deploy blocker), with CI green including compose-smoke | GitHub `main` |
| 2 | Owner enrols admin 2FA and a passkey on production. | production UI (the owner) |
| 3 | Fresh backup + restore test + R2 check on the VPS | VPS (writes a backup) |
| 4 | Deploy 7dc3f27 with `LIVE_MODE=dry` (build, clean worker stop, up), and the nginx config + reload | production |
| 5 | Post-deploy read checks (non-finite limits, withdrawals table) | production DB, read |
| 6 | Live canary on one operator account | real money |
| 7 | Users' accounts back on live | real money |
| — | `LIVE_QUOTE_CHECK=enforce` | **Not in this release** |
