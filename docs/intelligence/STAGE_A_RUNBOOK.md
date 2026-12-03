# Stage A runbook: isolated staging baseline (Phase 10)

**Status: prepared, not run.** Nothing has been provisioned, deployed or inspected. Every step that touches a
server needs the owner's explicit approval, one step at a time (table at the end).

Stage A is a **baseline**: the full application in its own staging project with every research flag **off** and
no real-money path. It answers one question: what does the system cost on this host without research? Stage B
(later, separate approval) turns research on with the balanced profile and compares against this baseline.

## 0. Owner decisions before anything starts

1. **Where staging runs.**
   - **Same VPS as production.** Free, but staging shares CPU, disk I/O and the provider quotas (DexScreener,
     GeckoTerminal at ~30/min per IP, the public Solana RPC) with production. Phase 9 measured the scanner's p95
     degrading under research on a 4-vCPU runner, so a same-host Stage B can slow production.
   - **Separate host.** Isolated, but it costs money: buying infrastructure needs its own approval.
   - Stage A alone (research off) on the same VPS is the lowest-risk start. Even so, it runs a second scanner,
     so it uses the shared quotas.
   - **Decided after the read-only inspection of 2026-12-03:** a separate host. The production host's CPU is
     contended and its memory is tight. The sizing is in STAGE_A_CHECKLIST.md.
2. **Provider keys.** Staging may run keyless (the default), or with its own keys. Never with production's
   trading keys. Shared provider keys share production's quota: the preflight warns about it.
3. **Order.** PR #2 is merged first, then the intelligence branch is synced with `main`, then staging. All of
   these need approval.

## 1. What isolates staging (checked by `deploy/staging/stage_a_preflight.py`, also in CI)

| Requirement | How |
|---|---|
| Separate containers, network, volumes | Compose project `alpha-staging` (production is `alpha-scanner`). Volumes become `alpha-staging_*`. External volumes and networks are refused. |
| Separate PostgreSQL and Redis | Staging's own `postgres` and `redis` services, with no published ports. `DATABASE_URL`, `INTEL_DATABASE_URL` and `REDIS_URL` must point at them; any other host fails. |
| Redis ACLs as in production | Redis is started by `deploy/redis/start.sh` (default user off; users `api`, `worker`, `intel`, `health`), publishes no port and sits only on the internal `data` network. api, worker and intel-worker each sign in as their own user (`REDIS_USERNAME`, `REDIS_PASSWORD_FILE`, exactly one secret `redis_<user>`); no password in any environment value or URL. Every `redis_*` secret file is under `./secrets-staging`, never production's `./secrets`. The dashboard is not on `data`; intel-worker is on `data` and `edge`. |
| Separate ports | Loopback only: API on 127.0.0.1:18000, dashboard on 127.0.0.1:13000. Production ports (8000/3000/5432/6379/80/443) fail. |
| No live trading | `LIVE_MODE` is off (or dry; dry is a warning in Stage A). `ETH_TRADER_MODE=off`. |
| No production wallet keys | `LIVE_PRIVATE_KEY`, `ETH_PRIVATE_KEY`, `LIVE_KEY_ENCRYPTION_KEY(S)`, any `*MNEMONIC*`/`*PRIVATE_KEY*` must be empty. The research worker refuses keys anyway. |
| Nothing reaches real users | `TELEGRAM_BOT_TOKEN` and `RESEND_API_KEY` must be empty. |
| Every intelligence flag off (Stage A) | Every `INTEL_*_ENABLED` is false in api, worker and intel-worker. `INTEL_HEALTH_GATES_ENABLED` is exempt. |
| Bounded research container | intel-worker uses the `balanced` profile, ≤ 0.5 CPU, ≤ 768 MB, read-only root. |
| No host escape | No privileged containers, no `network_mode: host`, no writable host binds. The only bind is `backend/data`, read-only. |

**Never restore a production backup into staging.** The production backup contains `backend/.env` (trading
keys) and user data. Staging starts from an empty database.

## 2. Start (after approval)

On the chosen host, in a **separate checkout** (not `/opt/alpha-scanner`), at the reviewed commit:

```sh
git clone --branch feature/alpha-intelligence-v2 <repo> ~/alpha-staging && cd ~/alpha-staging
git rev-parse HEAD                                   # record it
cp .env.staging.example .env.staging                 # set POSTGRES_PASSWORD (staging only); flags stay false
cp backend/.env.example backend/.env.staging         # leave every key, token and password empty
sudo SECRETS_DIR=secrets-staging bash deploy/redis/make_secrets.sh   # staging's own Redis ACL passwords
docker compose -p alpha-staging -f docker-compose.yml -f docker-compose.staging.yml --env-file .env.staging config > /tmp/staged.yml
python3 deploy/staging/stage_a_preflight.py /tmp/staged.yml --stage A     # must print "Stage A preflight: OK"
docker compose -p alpha-staging -f docker-compose.yml -f docker-compose.staging.yml --env-file .env.staging up -d --build
docker compose -p alpha-staging exec -T postgres psql -U alpha -d alpha -f - < deploy/postgres/intel_role.sql
docker compose -p alpha-staging ps                   # all healthy; intel-worker idle ("no research flag on")
P=alpha-staging bash deploy/redis/intel_bus_smoke.sh                               # research bus under the ACLs
P=alpha-staging SECRETS_DIR=secrets-staging FAIL_CLOSED=0 bash deploy/redis/acl_smoke.sh   # isolation and ACLs
```

Both smoke scripts must end with "all ... checks passed". A NOPERM, WRONGPASS or "refuses to start" line in any
log stops Stage A: fix the ACL or the secret, never widen a user's rights to make it pass.

Then create the staging admin account and enrol its 2FA. Admin 2FA is mandatory since PR #2.

## 3. Stage A baseline (at least 60 min of steady state)

```sh
bash deploy/staging/stage_a_baseline.sh 60 15 > stage_a_$(date -u +%Y%m%dT%H%MZ).txt
```

- **Warm-up:** 15 minutes, not counted. It covers the first scans, cache fill and the provider back-off settling.
- **Every minute:** CPU, memory and block I/O per staging container, plus load average and CPU pressure (PSI).
- **At the end:** scanner cycle count and p50/p95/p99, failed cycles, and container restarts and health.
- **Record:** the commit, the host (vCPU, RAM, disk), and whether the production stack ran on the same host
  during the run.
- **Valid only if:**
  - preflight passed;
  - all research flags were off;
  - no container restarted;
  - failed cycles stayed under 5 %;
  - no provider was blocked for more than 5 minutes (429 storms are logged by the worker).
- **Repeat** at least twice, at different hours. Report the median, and the spread between runs.

Stage B compares against these numbers with the unchanged Phase 7 gates (scanner p95 degradation < 5 %, and the
rest of STAGING_CHECKLIST.md §2). The gates are not relaxed.

## 4. Stage B preparation (prepared, NOT activated)

- `.env.staging`:
  - `INTEL_WORKER_PROFILE=balanced`, `INTEL_WORKER_CPUS=0.5`, `INTEL_WORKER_MEM=768m`.
  - Lean storage: `INTEL_RETENTION_DAYS=7`, `INTEL_ALPHA_V2_RETENTION_DAYS=7`.
- **Flags:** turned on one at a time, per STAGING_CHECKLIST.md §3.
- **Preflight:** `--stage B`. It still refuses keys, live mode and production hosts.
- **Needs:** a valid Stage A baseline, and the owner's approval.

## 5. Monitoring during staging

| What | Command (staging project only) |
|---|---|
| Health | `docker compose -p alpha-staging ps` |
| Resources | `docker stats --no-stream $(docker ps -q --filter label=com.docker.compose.project=alpha-staging)` |
| Research worker | `docker compose -p alpha-staging logs --since 10m intel-worker \| grep -E "resources\|throttl\|health"` |
| Errors | `docker compose -p alpha-staging logs --since 1h \| grep -ciE "error\|traceback"` |
| Scanner cycles | the SQL at the end of `stage_a_baseline.sh` |
| Production unaffected (same host) | the existing `alpha-watchdog` timer keeps alerting on production as before. Compare production's cycle p95 before and during the run from its own dashboard. Its database is not queried. |

**Stop at once** (`docker compose -p alpha-staging stop`) if any of these happen:

- production's watchdog alerts;
- host load stays above the vCPU count for 5 minutes;
- disk is ≥ 85 % full;
- production's scanner p95 rises more than 5 % against its normal level.

## 6. Rollback

- **A staging research flag:** set it to `false` in `.env.staging`, then
  `docker compose -p alpha-staging ... up -d intel-worker`.
- **Stop staging:** `docker compose -p alpha-staging stop` keeps the data.
- **Remove staging:** `docker compose -p alpha-staging down`. Add `-v` only to delete staging's own
  `alpha-staging_*` volumes, then `sudo rm -r secrets-staging`. Production is never named in any of these commands.
- **Redis ACL problem in staging** (NOPERM / WRONGPASS / research worker exit 78): stop the intel-worker
  (`docker compose -p alpha-staging stop intel-worker`; the scanner keeps running and turns the hand-over off if
  its own credentials fail). Rotate staging's passwords with
  `sudo SECRETS_DIR=secrets-staging bash deploy/redis/make_secrets.sh --rotate`, then
  `docker compose -p alpha-staging ... up -d --force-recreate redis api worker intel-worker`. Never turn the ACLs
  off in staging to get past it: staging must match production.
- **The PR #2 merge (if a defect shows up later):** a revert PR on `main`, `git revert -m 1 <merge commit>`,
  reviewed and merged with approval. Production runs whatever it was deployed from, and nothing here deploys.

## 7. Backup and restore (staging)

- **Staging backup:**
  `docker compose -p alpha-staging exec -T postgres pg_dump -U alpha -Fc alpha > staging_$(date -u +%F).dump`
- **Staging restore drill:** load it into a scratch database, never into staging's live one:
  ```sh
  docker compose -p alpha-staging exec -T postgres createdb -U alpha restore_drill
  docker compose -p alpha-staging exec -T postgres pg_restore -U alpha -d restore_drill --no-owner < staging_<date>.dump
  # compare row counts, then:
  docker compose -p alpha-staging exec -T postgres dropdb -U alpha restore_drill
  ```
- **Production:** the existing `alpha-backup` and `alpha-restore-test` timers (deploy/backup/README.md) are
  unchanged. Checking that a recent backup exists is part of the read-only inspection (listing only).

## 8. VPS read-only inspection (needs approval before it runs)

```sh
bash deploy/staging/vps_inspect.sh > /tmp/vps_inspect_$(date -u +%Y%m%dT%H%MZ).txt
```

**Collects:**
- host CPU, memory and disk, plus CPU pressure;
- containers, their limits, health and restart counts, and error **counts** for the last hour;
- Docker disk use and volumes;
- listening sockets and the firewall (if sudo is passwordless; otherwise skipped);
- nginx `server_name`, `listen` and `proxy_pass` lines;
- systemd services and timers, and the crontab;
- the deployed commit and `git status`;
- `.env` permissions (never contents);
- the backup listing.

**Does not:**
- print an environment variable, a `.env` file, a container environment or a log line;
- query PostgreSQL or Redis;
- restart, install or write anything.

Values that still look like secrets are masked.

**Not in the script (each needs its own approval):**
- production database size and the largest tables, via `pg_database_size` and `pg_stat_user_tables` (read
  queries, but production database access);
- production Redis memory and keys (`INFO memory`). Under the Redis ACLs no client user may run `INFO` (it is in
  `@dangerous`), and the ACLs are not loosened for it: take the Redis container's memory from `docker stats` instead.

## 9. Approvals (each separately)

| # | Action | Touches |
|---|---|---|
| 1 | Merge PR #2 (`development-v2`) into `main` with a merge commit | GitHub `main` |
| 2 | Merge `main` into `feature/alpha-intelligence-v2` and push | intelligence branch |
| 3 | Run `vps_inspect.sh` on the VPS | VPS, read-only |
| 4 | Read-only production DB / Redis size queries | production DB, read-only |
| 5 | Staging host choice (same VPS / new host; a new host is a purchase) | infrastructure |
| 6 | Start staging (§2) | staging host |
| 7 | Run the Stage A baseline (§3) | staging host |
| 8 | Stage B activation | staging host |
| 9 | Any production deploy, restart, config change or flag | production: not part of Phase 10 |
