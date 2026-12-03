# Staging checklist: research worker and Alpha V2

Nothing here has been done in production. Every research flag is off by default. Run these steps in a staging
copy (its own database and Redis) before any flag is turned on in production, and record the results.

## Exact commands (Phase 9; nothing has been provisioned)

On the staging host, in a checkout of the reviewed branch (Docker Compose v2.24+):

```sh
cp .env.staging.example .env.staging                 # set POSTGRES_PASSWORD; keep STAGING_LIVE_MODE=off
cp backend/.env.example backend/.env.staging         # app settings; leave every key empty
sudo SECRETS_DIR=secrets-staging bash deploy/redis/make_secrets.sh   # staging's own Redis ACL passwords (never ./secrets)
docker compose -p alpha-staging -f docker-compose.yml -f docker-compose.staging.yml --env-file .env.staging config > /tmp/staged.yml
python3 deploy/staging/stage_a_preflight.py /tmp/staged.yml --stage A   # includes the Redis ACL / network checks
docker compose -p alpha-staging -f docker-compose.yml -f docker-compose.staging.yml --env-file .env.staging up -d --build
docker compose -p alpha-staging exec -T postgres psql -U alpha -d alpha -f - < deploy/postgres/intel_role.sql
docker compose -p alpha-staging logs -f intel-worker   # "resources" line: profile, quota, nice, affinity status
# Redis ACLs and the research bus, live (both use only staging's project and its own credentials):
P=alpha-staging bash deploy/redis/intel_bus_smoke.sh
P=alpha-staging SECRETS_DIR=secrets-staging FAIL_CLOSED=0 bash deploy/redis/acl_smoke.sh
```

`FAIL_CLOSED=0` skips the checks that break a password on purpose (they run in CI compose-smoke on a throwaway
project). The checks need the dashboard running and `sudo` only for those skipped steps.

Benchmark on the staging host itself. The benchmarks **drop and recreate their schema** and use their own
stream prefixes (`bench<pid>`, `rec<pid>`), so they get a scratch database and a **scratch Redis**, never the
staging data. Staging's Redis enforces the ACLs (no user may touch `bench*` keys), so the bench gets a throwaway
`redis:7-alpine` on staging's internal network, removed right after; staging's own Redis and its ACLs are not
changed. The image has no `bench/`: the source is mounted read-only into a one-off container with the worker's
limits.

```sh
set -a; . ./.env.staging; set +a
docker compose -p alpha-staging exec -T postgres createdb -U alpha bench_scratch
docker run -d --rm --name alpha-staging-bench-redis --network alpha-staging_data redis:7-alpine --save "" --appendonly no
docker compose -p alpha-staging -f docker-compose.yml -f docker-compose.staging.yml --env-file .env.staging \
  run --rm --no-deps -v "$PWD/backend:/src:ro" -w /src --entrypoint sh intel-worker -c "
  B=postgresql+asyncpg://alpha:$POSTGRES_PASSWORD@postgres:5432/bench_scratch
  for i in 1 2 3 4 5; do python -m bench.isolation_bench --db \$B --redis redis://alpha-staging-bench-redis:6379/0 \
    --profiles full,balanced,lean --out /tmp/iso_\$i.json > /dev/null; done
  python bench/compare_isolation.py /tmp/iso_*.json --enforce
  python -m bench.storage_bench --db \$B"
docker stop alpha-staging-bench-redis
docker compose -p alpha-staging exec -T postgres dropdb -U alpha bench_scratch
```

Run it once with production-like load stopped and once with the staging scanner running; record both.

Rollback of anything research does: set its flag to `false` in `.env.staging`, then
`docker compose -p alpha-staging ... up -d intel-worker`. Remove staging entirely:
`docker compose -p alpha-staging down` (add `-v` only to delete staging's own volumes), then
`sudo rm -r secrets-staging` (staging's Redis passwords; production's `./secrets` is never touched).

## 0. Preconditions

- [ ] The branch is reviewed and merged by the owner. This document does not authorise a deploy.
- [ ] A database backup exists. The migrations create only `intel_*` tables.
- [ ] `deploy/postgres/intel_role.sql` has been applied, and the worker connects as `sirb_intel`, not as the owner
      role.
- [ ] The `intel-worker` environment holds no trading secret. The worker refuses to start if one is present: check
      its log.

## 1. Worker alone (no engines)

- [ ] `docker compose up -d intel-worker`. The healthcheck turns healthy within 60 s.
- [ ] The research dashboard shows the worker heartbeat, stream backlog 0, no dead letters and no flag warnings.
- [ ] Pause from the dashboard: consumption stops and the backlog grows only to its bound. Resume: it drains.
- [ ] `docker kill` the worker mid-stream: after the restart, the pending messages are claimed and nothing is
      duplicated (`intel_job_checkpoints` has no gap row).

## 2. Scanner impact (the Phase 7 targets; do not relax them)

Measure for 24 h without research, then 24 h with capture and discovery on. Compare the following.

- [ ] `scanner_runs` cycle time p95: degradation below 5 %.
- [ ] Hand-over p95 below 1 ms: `publisher` metrics on the scanner status.
- [ ] Ordinary API query p95 at most 2× idle.
- [ ] Live-order latency: no change outside noise. Paper trading only in staging; never sign or send.
- [ ] `publisher.dropped_*` is 0, or explained.
- [ ] Event-loop lag p99 on the API process.

If a target fails, record the bottleneck. PERFORMANCE_OPTIMIZATION.md lists the candidates: a shared PostgreSQL,
and a shared CPU on a small VPS.

## 3. Engines, one at a time

- [ ] `INTEL_OUTCOMES_ENABLED`, then `INTEL_SM_ENABLED`, then `INTEL_EARLY_ENABLED`. Wait 24 h between them and
      watch the database step timings and the throttle rows.
- [ ] `INTEL_ALPHA_V2_ENABLED` last.
  - The Alpha V2 tab shows evaluations with the EXPERIMENTAL / SIMULATED labels and no flag warnings.
  - "Reproduce" on a few evaluations reports identical results.
  - Measure the evaluations per hour and the on-disk bytes per evaluation (STORAGE_BUDGET.md has the CI
    measurement). Project 30 days of storage before leaving it on.
- [ ] Health gates: `health_gates` in the worker heartbeat is OK or WARN; force a FAIL (e.g. stop PostgreSQL for
      a minute in staging) and check a `research_throttled` row appears and the scanner keeps running.

## 4. Security

- [ ] The `/api/research/alpha/*` endpoints return 401 when signed out and 403 for an admin without MFA (needs
      PR #2's mandatory admin 2FA, which this branch is built on).
- [ ] `/api/research/alpha/ml-readiness` says NOT_READY; `/api/research/alpha/sample-size` shows the observed ICC.
- [ ] Bandit and pip-audit are clean in CI. The worker image runs read-only.

## 5. Sign-off

- [ ] Results recorded in TEST_REPORT.md with dates and the commit.
- [ ] The owner decides about production flags. Turning on Alpha V2 in production changes nothing in trading; it
      only collects shadow data.
