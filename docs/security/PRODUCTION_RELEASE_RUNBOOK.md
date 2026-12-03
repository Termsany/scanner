# Production release runbook: f681301 → `9e82392`

`9e82392` is the merge commit of PR #4 into `main`. It contains PR #2, PR #3 and the Redis fix.
**Do not deploy 7dc3f27**: its Redis setting refuses the api and worker.

> **Two candidates since the 2026-12-03 freeze** (RELEASE_FREEZE_2026-12-03.md):
> - **`9e82392`**, the frozen release candidate: the blocks below deploy exactly it, unchanged.
> - **`69f9d72`**, the newer `main` (+ Redis ACLs, recovery codes, Jupiter dry rehearsal), the **recommended**
>   target: the same blocks with the changes in "Delta for `69f9d72`" at the end of this page.
>
> Pick one before Block 2 and record it. Never mix the two (for example `69f9d72`'s compose file without
> `./secrets`).

**Status: prepared, not run.**
- Every block below is one approval (the numbers match the table at the end).
- The owner runs the blocks, or approves each one, on the VPS as root, in `/opt/alpha-scanner`.
- Never paste a key, `.env` content or a backup passphrase into chat or a ticket.

Deploy outside busy market hours. Live trading uses real money.

## 0. Pre-checks (owner, before block 1)
- [ ] PR #4 merged. `main` = `9e82392`, and every CI job on it is green, including **compose-smoke**.
- [ ] Owner checklist done (OWNER_ACCOUNT_CHECKLIST.md): admin 2FA and passkey, and `TELEGRAM_OWNER_USER_IDS` if
      the owner chat is a group.
- [ ] `LIVE_QUOTE_CHECK` is not set, or is `shadow`. **Never `enforce` in this release.**

## Block 1: backup, restore verification, R2 (approval 3)

```bash
cd /opt/alpha-scanner
git rev-parse HEAD                                    # record: expected f6813012ed4f…
git status --short                                    # expected: only untracked backfill/ and sirb-phase2-export.py

# fresh encrypted backup (pg_dump + backend/.env); prints "backup ok: <file> (<bytes>), r2=true|false"
systemctl start alpha-backup && journalctl -u alpha-backup -n 5 --no-pager
cat /var/lib/alpha-watchdog/backup.json               # {"at":…, "file":…, "size":…, "r2_configured":…, "r2":…}
ls -lht /var/backups/alpha-scanner | head -3          # the new file is the newest

# restore verification: decrypt, restore into a THROWAWAY container, compare row counts.
# NOTE: it counts rows in the live database too (read-only queries on production).
bash deploy/backup/restore_test.sh

# R2: the same file exists off-site (only if r2_configured is true). Uses the R2 keys in /etc/alpha-backup.env.
( set -a; . /etc/alpha-backup.env; set +a
  export RCLONE_CONFIG_R2_TYPE=s3 RCLONE_CONFIG_R2_PROVIDER=Cloudflare \
         RCLONE_CONFIG_R2_ACCESS_KEY_ID="$R2_ACCESS_KEY_ID" RCLONE_CONFIG_R2_SECRET_ACCESS_KEY="$R2_SECRET_ACCESS_KEY" \
         RCLONE_CONFIG_R2_ENDPOINT="https://$R2_ACCOUNT_ID.r2.cloudflarestorage.com"
  rclone lsl "r2:$R2_BUCKET/daily" | sort -k2,3 | tail -3 )
```

**Go only if:**
- `backup ok`, and `r2=true` (or R2 is knowingly not configured);
- `restore_test.sh` ends with matching row counts;
- the newest R2 object has the same name and size as the local file.

**Also confirm:** the owner holds a copy of `BACKUP_PASSPHRASE` **off the server**.

## Block 2: deploy `9e82392` in dry mode (approval 4)

```bash
cd /opt/alpha-scanner
cp -p backend/.env backend/.env.pre-release          # rollback copy (600, root; never leaves the server)
cp -p /etc/nginx/sites-enabled/scanner.da3m.io /root/scanner.da3m.io.pre-release

# 1. live trading to dry for the first stage (canary plan): new buys and sells are built and checked, never sent
grep -E '^(LIVE_MODE|ETH_TRADER_MODE|LIVE_QUOTE_CHECK)=' backend/.env     # names and modes only, no keys
sed -i 's/^LIVE_MODE=.*/LIVE_MODE=dry/' backend/.env
grep -q '^LIVE_MODE=dry$' backend/.env && echo "LIVE_MODE=dry"

# 2. code
git fetch origin
git merge --ff-only 9e823920608224a440753b0de1047f8b0c4988be                         # fails (safely) if main moved or the checkout diverged
git rev-parse HEAD                                    # must print 9e823920608224a440753b0de1047f8b0c4988be

# 3. images (new cryptography wheel, CSP headers, quote check)
docker compose build api worker dashboard

# 4. clean worker stop first: it hands back the trading lease
docker compose stop worker
docker compose up -d redis                            # applies the new Redis command (no persistence: cache empties)
docker compose up -d api
timeout 180 bash -c 'until [ "$(docker inspect -f {{.State.Health.Status}} alpha-scanner-api-1)" = healthy ]; do sleep 5; done' && echo api healthy
docker compose up -d worker dashboard
docker compose ps
```

The new tables (`withdrawals`, `withdraw_addresses`) and columns (`users.withdraw_allowlist_on`,
`user_sessions.mfa`) are created by the API at start, with no manual migration.

## Block 3: nginx (approval 4, same window)

The live file carries certbot's TLS lines. Merge, do not overwrite.

```bash
diff -u /etc/nginx/sites-enabled/scanner.da3m.io deploy/nginx/alpha-scanner.conf | less
# apply the repo's changes into the live file, keeping the certbot listen/ssl_* lines:
#   limit_req_zone alpha_api + limit_conn_zone alpha_ws (top of the file), server_tokens off,
#   X-Forwarded-For $remote_addr (both /api locations), the wider auth regex,
#   limit_req alpha_api in /api/, limit_conn alpha_ws 20 in /ws/
nano /etc/nginx/sites-enabled/scanner.da3m.io
nginx -t && systemctl reload nginx
```

## Block 4: smoke test (right after blocks 2 and 3)

```bash
curl -fsS http://127.0.0.1:8300/healthz && echo
curl -sI https://scanner.da3m.io/ | grep -iE '^(HTTP|content-security-policy|x-frame-options|strict-transport)'
curl -s -o /dev/null -w '%{http_code}\n' https://scanner.da3m.io/api/me/login     # not 5xx
docker compose exec -T redis redis-cli ping                                         # PONG
docker compose exec -T api python -c "import asyncio,redis.asyncio as r;print(asyncio.run(r.from_url('redis://redis:6379/0').ping()))"   # True
docker compose logs --since 5m worker | grep -E 'trading lease|engine|Traceback' | tail -20
python3 deploy/monitor/watchdog.py                                                  # no new alert
```

**In the browser (owner):**
- user sign-in works; admin sign-in asks for the second factor;
- the dashboard loads with **no CSP errors** in the console (token images, charts, live WebSocket);
- `/me`: "Show key" is disabled without 2FA;
- Telegram: `/live` from the owner chat answers.

**Rate limit:** 12 wrong passwords from one IP give 429.

**Not run here:** the non-finite-limits query and the withdrawals check from DEPLOYMENT_CHECKLIST.md. They read
the production database, which is approval 5.

## Block 5: monitoring (first hour, then daily during the canary)

```bash
docker compose ps; docker stats --no-stream $(docker compose ps -q)
docker compose logs --since 1h worker | grep -cE 'Traceback|ERROR'
docker compose logs --since 1h worker | grep -E 'refused before signing|could not be checked|transaction refused' | tail
docker compose logs --since 1h worker | grep -E 'quote check shadow' | grep -oE '\[[a-z_]+\]' | sort | uniq -c   # shadow verdict codes
docker compose logs --since 1h api | grep -c ' 503 '
tail -n 200 /var/log/nginx/access.log | awk '$9==429' | wc -l
```

**Stop and roll back when:**
- sign-in is broken for everyone;
- the worker keeps restarting, or holds no trading lease after 5 minutes;
- the CSP breaks pages and a quick config fix is not possible;
- unexplained `transaction refused` appears on **sells**.

## Block 6: rollback (approval: owner's OK at the time)

```bash
cd /opt/alpha-scanner
# 0. withdrawals in flight must be settled first (read query: part of the rollback approval)
docker compose exec -T postgres psql -U alpha -d alpha -c "SELECT id, account, status, signature FROM withdrawals WHERE status IN ('pending','sent','unknown');"
docker compose stop worker
git checkout --detach f6813012ed4f
cp -p backend/.env.pre-release backend/.env
docker compose build api worker dashboard && docker compose up -d
cp -p /root/scanner.da3m.io.pre-release /etc/nginx/sites-enabled/scanner.da3m.io && nginx -t && systemctl reload nginx
docker compose ps && curl -fsS http://127.0.0.1:8300/healthz
```

- **Schema:** it stays, because the old code ignores the new tables and columns.
- **Wallet keys:** this release writes them exactly as before (key `v1`), and `rotate-keys --apply` must not have
  been run.
- **Security exposure:** a rollback reopens SEC-01..SEC-30, so keep the window short.

## Block 7: live canary (approvals 6 and 7)

1. **Dry, 24–48 h.** Grep `refused before signing` and `could not be checked`. Dry does **not** exercise the
   Jupiter path (M1).
2. **One operator-owned account, live, small size, 24 h.** Set `LIVE_MODE=live`, then
   `docker compose up -d worker` after a clean `stop`. Every buy and sell lands. Any `transaction refused` is
   reviewed before anything is loosened.
3. **Users' accounts.**

## Approvals (each separately)

| # | Action |
|---|---|
| 1 | Merge PR #4 into `main` (merge commit) |
| 2 | Owner checklist (the owner, in the app) |
| 3 | Block 1: backup, restore test (reads live row counts), R2 listing |
| 4 | Blocks 2–4: `.env` LIVE_MODE=dry, deploy `9e82392`, nginx reload, smoke test |
| 5 | Post-deploy read queries on the production database (DEPLOYMENT_CHECKLIST.md) |
| 6 | Live canary on one operator account (real money) |
| 7 | Users' accounts back to live |
| — | `LIVE_QUOTE_CHECK=enforce`: not in this release |

## Delta for `69f9d72` (the recommended target; same approvals)

Everything above applies, with these changes. `69f9d72` = `9e82392` + PR #5 (Redis ACLs and the internal network,
docs/security/REDIS_ACL.md), PR #6 (recovery codes, RECOVERY_CODES.md), PR #7 (Jupiter dry rehearsal,
JUPITER_DRY_REHEARSAL.md).

**Pre-checks (0), added:**
- [ ] `main` = `69f9d72dcdf24c7107c0250992c4c3836ba34a1a` (or the merge of PR #9 on top, if the owner approved
      it), with every CI job green, including **compose-smoke** (it runs every Redis ACL and network check on the
      real compose file).
- [ ] The owner has made a recovery-code set after enrolling 2FA, and stored it offline.

**Block 2, step 2:** the target is `69f9d72dcdf24c7107c0250992c4c3836ba34a1a`:

```bash
git merge --ff-only 69f9d72dcdf24c7107c0250992c4c3836ba34a1a
git rev-parse HEAD                                    # must print 69f9d72dcdf24c7107c0250992c4c3836ba34a1a
```

**Block 2, step 4 is replaced** (the network change recreates every service, postgres included; seconds of
outage, the volume is kept; Redis's cache empties, as on every Redis restart):

```bash
bash deploy/redis/make_secrets.sh                     # ./secrets/redis_{api,worker,health}.pw; prints names only
docker compose stop worker                            # hands back the trading lease
docker compose up -d postgres redis                   # new networks; Redis with the ACL users
docker compose up -d api
timeout 180 bash -c 'until [ "$(docker inspect -f {{.State.Health.Status}} alpha-scanner-api-1)" = healthy ]; do sleep 5; done' && echo api healthy
docker compose up -d worker dashboard
docker compose ps                                     # redis healthy (health user), api healthy, worker running
docker compose logs --since 5m api worker | grep -E 'NOPERM|WRONGPASS|NOAUTH|credentials' || echo "no Redis auth errors"
```

If compose refuses to start because `./secrets` is missing, nothing was changed: run `make_secrets.sh` and repeat.

**Block 4, the two Redis lines are replaced** (no client may use Redis anonymously any more):

```bash
docker compose exec -T redis sh -c 'REDISCLI_AUTH="$(cat /run/secrets/redis_health)" redis-cli --no-auth-warning --user health ping'   # PONG
docker compose exec -T api python -c "import asyncio,redis.asyncio as r;from app.config import get_settings as g;print(asyncio.run(r.from_url(g().redis_dsn()).ping()))"   # True
```

**Block 5, added:** `docker compose logs --since 1h api worker | grep -cE 'NOPERM|WRONGPASS'` must stay 0. During
the dry stage, also watch `swap build failed`, `refused before signing` and `quote check` on dry Jupiter trades:
under `69f9d72` the dry stage exercises the Jupiter checks (M1 closed for build and pre-signing checks; there is
still no simulation and no send in dry).

**Block 6 (rollback), first choice: back to `9e82392`** (keeps PR #2 and #3; no data step):

```bash
docker compose stop worker
git checkout --detach 9e823920608224a440753b0de1047f8b0c4988be
docker compose build api worker dashboard && docker compose up -d --force-recreate   # default network, Redis without ACL users
docker compose ps
```

- `./secrets` can stay: the old compose file ignores it.
- The `recovery_codes` table stays: the old code ignores it (the codes stop working; `admin_tools reset-2fa`
  remains).
- Rolling back to `9e82392` reopens the unauthenticated-Redis exposure: keep the window short. The full rollback to
  f681301 (above) is unchanged.
- Quick fix without a rollback: `LIVE_DRY_REHEARSE_JUPITER=false` turns the dry Jupiter rehearsal off.

