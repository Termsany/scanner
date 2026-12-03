# Redis: isolation, ACL sign-in, least privilege

**Status:** prepared on `security/redis-acl` and checked in CI (compose-smoke). It has **not** been deployed.

The release candidate `9e82392` runs Redis with `protected-mode no` on the compose network:
- there is no authentication;
- every container, the dashboard included, can read and write every key;
- that includes `sec:v2:*`, the token-security cache. The scanner trusts it, and so does the live copy engine's
  scanner check, which trades real money.

This change closes those gaps.

## What changes

| Area | Before (`9e82392`) | After |
|---|---|---|
| Network | One default bridge for postgres, redis, api, worker and dashboard. | `data` is `internal: true` (no route out): only postgres, redis, api and worker. `edge` (bridge): api, worker and dashboard. |
| Who reaches Redis / PostgreSQL | Every container. | api and worker only. The dashboard cannot resolve them. |
| Redis egress | Full internet. | None (internal network). |
| Authentication | None. The default user has every right. | The default user is **off**. Each client signs in as its own ACL user. |
| Passwords | — | Compose secret files (`./secrets/*.pw`, 256 random bits each). Redis receives only SHA-256 hashes. Clients read the file through `REDIS_PASSWORD_FILE`. The password is never in the environment, never in `REDIS_URL`, and never on a command line. |
| Commands | All of them, including FLUSHALL, CONFIG, KEYS and DEBUG. | `+@connection +@read +@write +@transaction +@pubsub`, minus `@dangerous` and `@admin`. |
| Healthcheck | `redis-cli ping` as default | the `health` user, which may run only `PING` |

## ACL users (`deploy/redis/start.sh`)

| User | Keys | Channels | Why |
|---|---|---|---|
| `default` | none | none | off: an anonymous client gets `NOAUTH` |
| `health` | none | none | `PING` only (container healthcheck) |
| `api` | `rl:*` `chart:*` `ai:*` `gecko:*`, **read-only** `livepx:*` | subscribe `alpha:signals` (no PUBLISH) | sign-in limiter, chart / AI caches, GeckoTerminal budget, live prices for the UI, WebSocket fan-out |
| `worker` | `sec:*` `sig:*` `gecko:*` `livepx:*` | `alpha:signals` | security cache, signal de-duplication, GeckoTerminal budget, live prices, announcing signals |

So:
- **The api cannot read or forge the security cache.** A compromise of the internet-facing process cannot make the
  scanner or the live engine trust a scam token.
- **The api cannot forge live prices.**
- **The worker cannot reset sign-in counters.**
- **Nobody can wipe or reconfigure Redis.**

## Client inventory (every Redis client in the code)

| Client | Process | User | Commands / keys |
|---|---|---|---|
| `users._redis` (sign-in limiter) | api | api | MGET, MULTI/INCR/EXPIRE/EXEC, DEL on `rl:*` |
| `Cache` (`main.py`): chart, AI, gecko budget | api | api | GET, SET EX, INCR, EXPIRE on `chart:v1:*`, `ai:v2:*`, `gecko:*` |
| `live_prices` read | api | api | GET `livepx:*` |
| `ws.SignalHub._redis_loop` | api | api | SUBSCRIBE `alpha:signals` |
| `Cache` (`scanner_worker.py`) | worker | worker | GET/SET `sec:v2:*`; SET NX `sig:*`; `gecko:*`; PUBLISH `alpha:signals` |
| `live_prices.publish` | worker | worker | SET EX `livepx:*` |
| redis healthcheck | redis | health | PING |

**Every client builds its URL with `Settings.redis_dsn()`.** When `REDIS_PASSWORD_FILE` is set, it puts
`REDIS_USERNAME` and the file's password into the URL, percent-encoded.

**When the file is set but missing, unreadable or empty**, `RedisCredentialsError` is raised:
- the sign-in limiter answers **503** (fail closed, `RATE_LIMIT_FAIL_CLOSED`, as when Redis is down);
- the caches fall back to memory (logged as an error);
- the WebSocket hub retries.

**A wrong password** gives Redis `WRONGPASS`, with the same results. **A missing ACL rule** shows up as `NOPERM`
in the logs, and CI checks that there are none.

**Not on this branch:** `feature/alpha-intelligence-v2` adds the RedisBus streams, `intel-worker` and the intel
CLI. When that branch is synced, they need:
- an `intel` ACL user with their stream keys;
- the same `redis_dsn()` call;
- their own secret.

Until then, a merge of that branch must not ship with this compose file unchanged. The intel clients would be
refused, and that is fail closed, not a leak.

## Tests

- `backend/tests/test_redis_acl.py` (unit and static):
  - DSN building, encoding, IPv6;
  - a missing or empty file raising;
  - the limiter giving 503 and never connecting without credentials;
  - the cache memory fallback;
  - the compose networks and secrets;
  - the ACL rules: default off, no `allkeys` or `+@all`, the api without `sec:*`, the api unable to publish, hashed
    passwords only.
- `deploy/redis/acl_smoke.sh` (live, in the CI compose-smoke job, against the real compose file):
  - an anonymous client is refused;
  - each client can do its job;
  - cross-prefix access, FLUSHALL, KEYS and CONFIG are refused;
  - the dashboard cannot reach Redis or PostgreSQL;
  - Redis cannot reach the internet;
  - there is no NOPERM in the logs;
  - a wrong api password makes the limiter answer 503.
- CI also checks that no plaintext password appears in any container's config (`docker inspect`) or on the
  redis-server command line.

## Migration (one maintenance window; needs the owner's approval, like any deploy)

On the server, as root, in the checkout. **Run the backup block of the release runbook first.**

```bash
bash deploy/redis/make_secrets.sh          # ./secrets/redis_{api,worker,health}.pw (0400; dir 0711); prints names only
git merge --ff-only <merge commit of this PR>
docker compose build api worker
docker compose stop worker                 # hands back the trading lease
docker compose up -d                       # recreates every service: new networks, Redis with ACL users
docker compose ps                          # redis healthy (health user), api healthy, worker running
docker compose logs --since 5m api worker | grep -E 'NOPERM|WRONGPASS|NOAUTH|credentials' || echo "no Redis auth errors"
```

**Risks:**
- **PostgreSQL is recreated** (network change): a short outage, measured in seconds. The data volume is kept.
- **The Redis cache empties:** there is no persistence, as before. Security results are fetched again, signal
  de-duplication restarts (the database still de-duplicates), and sign-in counters reset.
- **`secrets/` must exist before `up`.** Otherwise compose refuses to start, which is safe but means downtime.
- **Hand-made tools that used `redis-cli` without a user stop working.** In particular, the release runbook's smoke
  test line `docker compose exec redis redis-cli ping` becomes:
  ```bash
  docker compose exec -T redis sh -c 'REDISCLI_AUTH="$(cat /run/secrets/redis_health)" redis-cli --no-auth-warning --user health ping'
  ```
  The api line becomes:
  ```bash
  docker compose exec -T api python -c "import asyncio,redis.asyncio as r;from app.config import get_settings as g;print(asyncio.run(r.from_url(g().redis_dsn()).ping()))"
  ```
- **The dashboard image** must not need Redis or PostgreSQL. It does not: the browser reaches the api through nginx.

## Rotation

```bash
bash deploy/redis/make_secrets.sh --rotate
docker compose up -d --force-recreate redis api worker
```

- This takes a few seconds without the cache.
- Sign-in answers 503 until api and Redis agree, which is fail closed.

## Rollback

```bash
docker compose stop worker
git checkout --detach <previous commit>     # e.g. 9e82392
docker compose up -d --force-recreate        # back to the default network and Redis without ACL users
```

- Nothing in PostgreSQL changes, so there is no data migration to undo.
- `./secrets` can stay; the old compose file ignores it.
- A rollback reopens the exposure described at the top, so keep the window short.
