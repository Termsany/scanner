# Production release runbook: f681301 → `8be7eff` (final), fallback `9e82392`

`9e82392` is the merge commit of PR #4 into `main`. It contains PR #2, PR #3 and the Redis fix.
**Do not deploy 7dc3f27**: its Redis setting refuses the api and worker.

> **Final release SHA: `8be7eff22e88659b0e486f173041d5d706c3ac3a`** (`main` after PR #9; release freeze,
> RELEASE_FREEZE_2026-12-03.md). It is `9e82392` + PR #5 (Redis ACLs), PR #6 (recovery codes), PR #7 (Jupiter dry
> rehearsal) and PR #9 (SOL price cache). Main CI run 47163460791: backend, frontend and compose-smoke green.
>
> - **Deploy `8be7eff`:** the blocks below, with the changes in "Final release `8be7eff`" at the end of this page,
>   and Block 1b (trading state before dry), which applies to both targets.
> - **Fallback `9e82392`:** the blocks below exactly as written. Its Redis limitation stays: no authentication,
>   `protected-mode no`, every container on the compose network (the dashboard included) can read and write every
>   key (the security cache, live prices, the sign-in counters). Use it only if `8be7eff` cannot be deployed.
>
> Pick one before Block 2 and record it. Never mix the two (for example `8be7eff`'s compose file without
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

## Block 1b: trading state before dry mode (approval 3b; reads the production database)

**Why:** in dry mode the engine works only with `mode = 'dry'` positions (every query filters on
`LivePosition.mode`, live.py `_mine`). Open **live** positions are **not managed at all** during the dry stage: no
leader-exit copy, no owner target or stop, no queued manual sell. Withdrawals answer 409 in dry mode before an
in-flight one is settled. So the real-money state is settled or knowingly accepted **before** the switch.

```bash
cd /opt/alpha-scanner
# 1. stop new buys, keep exits running (pause blocks buys only; sells keep mirroring)
#    Telegram from the owner chat: /live off      (or the Pause switch on /live)
# 2. what real money is open (read only)
docker compose exec -T postgres psql -U alpha -d alpha -c "SELECT coalesce(account,'main') AS account, count(*) AS open, round(sum(cost_usd)::numeric,2) AS cost_usd FROM live_positions WHERE mode='live' AND status='open' GROUP BY 1 ORDER BY 1;"
docker compose exec -T postgres psql -U alpha -d alpha -c "SELECT id, coalesce(account,'main') AS account, symbol, manual_sell_frac FROM live_positions WHERE mode='live' AND status='open' AND manual_sell_frac IS NOT NULL;"
docker compose exec -T postgres psql -U alpha -d alpha -c "SELECT id, account, status, signature, created_at FROM withdrawals WHERE status IN ('pending','sent','unknown');"
#    on f681301 (production today) the withdrawals table does not exist yet ("relation ... does not exist": this
#    release creates it); then check that no withdrawal request is running:
docker compose logs --since 15m api | grep -iE 'withdraw' | tail -10
# 3. nothing in flight: no buy or sell in the last 3 minutes (a send re-broadcasts until its blockhash expires, ~90 s)
docker compose logs --since 3m worker | grep -E 'buy|sell|sendTransaction|rebroadcast' | grep -v ' paused' | tail -20
```

**Go to Block 2 only when:**
- **Open live positions** (query 2a): either **none**, or the owner decided for each account:
  - **close first:** sell them while still live (the Sell button on /live, or the leader exits) and repeat 2a; or
  - **hold unmanaged:** the owner accepts that nothing sells them automatically during the whole dry stage, and
    watches them in the wallet. A sale by hand in the wallet during dry is booked by the live engine once live
    resumes (hand-sale reconciliation, `live_reconcile_seconds`), not before.
- **Queued manual sells** (2b): none. A queued sell is not executed in dry; let it finish while live.
- **Withdrawals** (2c): **none** in `pending`, `sent` or `unknown` (or, on f681301 without the table, no
  withdrawal request in the api log of the last 15 minutes). A `sent` / `unknown` row may already have moved
  SOL on-chain: check its signature on Solscan and let a live withdrawal request settle it before the switch.
  Users cannot withdraw during the dry stage (409 "Withdrawals work only when trading is live"): tell them first.
- **In flight** (3): no buy or sell lines in the last 3 minutes after the pause.
- **ETH** (`ETH_TRADER_MODE`): if it is `live`, run 2a with `account = 'eth'` (ETH positions live under account
  `eth`) and apply the same rule; Block 2 sets it to `off`.

## Block 2: deploy in dry mode (approval 4)

```bash
cd /opt/alpha-scanner
cp -p backend/.env backend/.env.pre-release          # rollback copy (600, root; never leaves the server)
cp -p /etc/nginx/sites-enabled/scanner.da3m.io /root/scanner.da3m.io.pre-release

# 1. live trading to dry for the first stage (canary plan): new buys and sells are built and checked, never sent
grep -E '^(LIVE_MODE|ETH_TRADER_MODE|LIVE_QUOTE_CHECK)=' backend/.env     # names and modes only, no keys
sed -i 's/^LIVE_MODE=.*/LIVE_MODE=dry/' backend/.env
grep -q '^LIVE_MODE=dry$' backend/.env && echo "LIVE_MODE=dry"
# the EVM trader off for the whole dry deployment (off = its loop never starts; it holds no key unless live)
if grep -q '^ETH_TRADER_MODE=' backend/.env; then sed -i 's/^ETH_TRADER_MODE=.*/ETH_TRADER_MODE=off/' backend/.env; fi
grep -E '^ETH_TRADER_MODE=' backend/.env || echo "ETH_TRADER_MODE unset (default off)"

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
| 1 | Merge into `main`: done (PRs #2–#9 merged; final `8be7eff`) |
| 2 | Owner checklist (the owner, in the app): 2FA, passkey, Telegram owner, backup passphrase |
| 3 | Block 1: backup, restore test (reads live row counts), R2 listing |
| 3b | Block 1b: pause buys, read open live positions / queued sells / withdrawals, settle or accept them |
| 4 | Blocks 2–4: `.env` LIVE_MODE=dry and ETH_TRADER_MODE=off, Redis secrets, deploy `8be7eff`, nginx reload, smoke test |
| 4b | Block 4b: recovery-code set (the owner, in the app, after the deploy) |
| 5 | Post-deploy read queries on the production database (DEPLOYMENT_CHECKLIST.md) |
| 6 | Live canary on one operator account (real money) |
| 7 | Users' accounts back to live |
| — | `LIVE_QUOTE_CHECK=enforce`: not in this release |

## Final release `8be7eff` (changes to the blocks above; same approvals)

Everything above applies, with these changes. `8be7eff` = `9e82392` + PR #5 (Redis ACLs and the internal network,
docs/security/REDIS_ACL.md), PR #6 (recovery codes, RECOVERY_CODES.md), PR #7 (Jupiter dry rehearsal,
JUPITER_DRY_REHEARSAL.md), PR #9 (SOL price cache: an unset price is never served as fresh).

**Pre-checks (0), replaced:**
- [ ] `main` = `8be7eff22e88659b0e486f173041d5d706c3ac3a`, every CI job green including **compose-smoke** (main CI
      run 47163460791; compose-smoke runs every Redis ACL and network check on the real compose file).
- [ ] Owner checklist §1, §2, §4 and §5 done **before** the deploy (2FA, passkey, Telegram owner, backup
      passphrase). **Recovery codes are not a pre-check:** f681301 has no such feature. They are Block 4b.
- [ ] `LIVE_QUOTE_CHECK` unset or `shadow`. **Never `enforce`.**

**Block 2, step 2:** the target is `8be7eff22e88659b0e486f173041d5d706c3ac3a`:

```bash
git merge --ff-only 8be7eff22e88659b0e486f173041d5d706c3ac3a
git rev-parse HEAD                                    # must print 8be7eff22e88659b0e486f173041d5d706c3ac3a
```

**Block 2, step 4 is replaced.** Review notes:
- **Redis secrets:** `make_secrets.sh` exists only from this release on, so it runs **after** `git merge` (step 2).
  It writes `./secrets/redis_{api,worker,health}.pw` (256 random bits each, no newline; api / worker files owned
  by uid 10001, the app images' user; health root-only; directory 0711). They are not in the backup: after a
  restore, run it again (new passwords; nothing else depends on them).
- **PostgreSQL is recreated** because its network changes (default → internal `data`). Same image
  (`postgres:16-alpine`), same named volume `pgdata`: the data stays. Outage: seconds, while the worker is
  already stopped. The fresh backup of Block 1 is the safety net.
- **Redis is recreated** with the ACL users; its cache empties (no persistence, as before): sign-in counters
  reset, security results are fetched again.
- **Fail closed:** until api and Redis agree, sign-in and money endpoints answer 503.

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

**Block 4b: recovery codes (approval 4b; the owner, in the app, right after Block 4):**
- [ ] Sign in to the admin account with the second factor (a fresh sign-in: regenerating needs a two-step sign-in
      within the last 15 minutes, the password and a current authenticator code).
- [ ] Account menu → **Two-step codes** → the **Recovery codes** panel ("none yet") → make a set (10 codes, shown
      **once**; "I saved them" closes it). Store them offline (paper or a password manager entry that is not on the
      TOTP phone). Never in chat, a ticket or the server.
- [ ] The panel then shows "10 of 10 left". Do not test a code (each works once); the sign-in path is covered by CI.
- [ ] Update OWNER_ACCOUNT_CHECKLIST.md §3: recovery codes now exist; the shell reset stays the last resort.

**Block 5, added:** `docker compose logs --since 1h api worker | grep -cE 'NOPERM|WRONGPASS'` must stay 0. During
the dry stage, also watch `swap build failed`, `refused before signing` and `quote check` on dry Jupiter trades:
under `8be7eff` the dry stage exercises the Jupiter checks (M1 closed for build and pre-signing checks; there is
still no simulation and no send in dry).

**Execution during the dry deployment (verified in the code at `8be7eff`):**
- **Solana:** with `LIVE_MODE=dry` every account runs a dry executor. The account's key is still loaded (the
  rehearsal builds the swap for the real wallet address), but every way out to the network refuses in dry: RPC
  send methods, the Sender endpoint and the swap send all go through `JupiterExecutor._may_send`, which raises
  and logs CRITICAL unless the executor is live; `sign_transfer` (withdrawals) refuses unless live, and the
  withdrawal endpoint answers 409 before that. Tested by `tests/test_jupiter_dry_rehearsal.py`.
- **EVM:** `ETH_TRADER_MODE=off` (Block 2): its loop never starts. Even in `dry` it holds no key (the signing
  account is created only in `live`), so it cannot sign `eth_sendRawTransaction`.
- **Dry fills** are written as `mode = 'dry'` positions with `dry-…` signatures; they never mix with live ones.
- **Jupiter quota:** the dry rehearsal adds one `/swap` build per dry trade on the low-priority queue.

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

