# Rollback plan

The release is code and configuration only. The single schema change is a **new** table (`withdrawals`); nothing
existing is altered, so rolling back needs no data migration.

## When to roll back
- Sign-in broken for everyone (for example Redis unreachable and the API answering 503).
- Trading engine not trading after 5 minutes although the lease log line is missing or engines keep stopping.
- Dashboard broken by the CSP (blank pages, blocked API calls) and a config fix is not quick.

## Quick fixes before a full rollback
| Symptom | Fix (env var in `backend/.env`, then restart api/worker) |
|---------|-----------------------------------------------------------|
| 503 "Security check unavailable" | Start Redis (`docker compose up -d redis`); last resort `RATE_LIMIT_FAIL_CLOSED=false` (limits fall back to per-process memory) |
| Owner Telegram buttons refused | Set `TELEGRAM_OWNER_USER_IDS` (group owner chat) |
| ETH trades all refused ("router ... not on ETH_ROUTER_ALLOWLIST") | Set the right router in `ETH_ROUTER_ALLOWLIST` |
| Fewer ETH entries | `ETH_REQUIRE_KNOWN_SECURITY=false` (old behavior) |
| Engine waits "another worker holds the trading lease" | Make sure only one worker runs; a stale lease expires within 120 s; or `DELETE FROM tracker_cursors WHERE key = 'lease:live-trader';` with every worker stopped |
| Real client IPs show as the proxy | Add the proxy's address range to `TRUSTED_PROXIES` |
| Admin locked out (lost phone) | `docker compose exec api python -m app.admin_tools reset-2fa <email>`, sign in, enroll again |
| Every Jupiter trade "transaction refused" | Pause trading (`/live off`), send the log line for review. Do not add programs to `LIVE_TX_EXTRA_PROGRAMS` without understanding them |
| `NOPERM` / `WRONGPASS` / `NOAUTH` in api or worker logs, or sign-in 503 right after deploying `8be7eff` (Redis ACLs) | The containers and Redis read different secret files: `docker compose up -d --force-recreate redis api worker` (after `make_secrets.sh --rotate` if a file was damaged). A `NOPERM` that persists is a missing ACL rule: roll back to `9e82392`; never widen a user's rights on the server |
| Dry Jupiter trades fail with `swap build failed` (`8be7eff`) | That is the dry rehearsal showing what live would refuse; to turn it off: `LIVE_DRY_REHEARSE_JUPITER=false` |
| Admin lost the phone and has recovery codes (`8be7eff`) | Sign in with a recovery code instead of the authenticator code, then enrol again; `reset-2fa` stays the fallback |
| Jupiter trades fail with "simulation unavailable" | RPC problem: fix the RPC; `LIVE_TX_SIMULATE_JUPITER=false` only as a reviewed, temporary step (the static check stays on) |

## Full rollback (owner's OK)

The final release is **`8be7eff`** (RELEASE_FREEZE_2026-12-03.md). Rollback targets, in order:
1. **`9e82392`** (PRODUCTION_RELEASE_RUNBOOK.md, "Final release `8be7eff`", Block 6): no data step; `./secrets`
   and the `recovery_codes` table stay and are ignored. **Its Redis limitation returns:** no authentication,
   `protected-mode no`, every container on the compose network (the dashboard included) can read and write every
   key, including the security cache, live prices and the sign-in counters. Keep that window short.
2. **f681301** (the steps below): also reopens SEC-01..SEC-30.

Rolling back during the **dry** stage changes no money: dry positions are `mode = 'dry'` rows that live code never
trades. Keep `LIVE_MODE=dry` in `.env` across the rollback; going back to live is its own approval.
1. `/live off` (pause new buys).
2. `docker compose stop worker` (clean stop releases the lease).
3. `git checkout <previous main commit>` (the commit before the merge; `git log --first-parent main`).
4. `docker compose build api worker dashboard && docker compose up -d`.
5. nginx: restore the previous `alpha-scanner.conf`, `nginx -t`, reload.
6. `/live on`.

The `withdrawals` table stays (the old code ignores it). Before rolling back, check no row is `pending`, `sent` or
`unknown` (`SELECT * FROM withdrawals WHERE status IN ('pending','sent','unknown');`): settle any on Solscan first,
because the old code does not know about them and would allow a new withdrawal while one can still land.

Key rotation: this release writes secrets exactly as before (key `v1`). If `rotate-keys --apply` was ever run to
another key id, old code cannot read those rows: before rolling back, rotate back (`LIVE_KEY_ENCRYPTION_KEY_ID=v1`,
keep the other key configured, `rotate-keys --apply`).

Rolling back re-opens every fixed finding (SEC-01 … SEC-20): keep the window short.
