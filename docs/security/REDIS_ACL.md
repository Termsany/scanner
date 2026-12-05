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
| `worker` | `sec:*` `sig:*` `gecko:*` `livepx:*` `sirb:intel:*` | `alpha:signals` | security cache, signal de-duplication, GeckoTerminal budget, live prices, announcing signals, the research hand-over (XADD, XLEN) and the publisher metrics key |
| `intel` | `sirb:intel:*` `intel:budget:*` `gecko:calls:*` `gecko:blocked` | **none** | the research worker: Redis Streams consumer groups (XREADGROUP, XACK, XAUTOCLAIM, XPENDING, XGROUP), its heartbeat, the publisher metrics, the research control key, the provider call budgets. Own command set `INTEL_CMDS`: no pub/sub, no SCAN / RANDOMKEY, no dangerous or admin commands |

So:
- **The api cannot read or forge the security cache.** A compromise of the internet-facing process cannot make the
  scanner or the live engine trust a scam token.
- **The api cannot forge live prices.**
- **The worker cannot reset sign-in counters.**
- **Nobody can wipe or reconfigure Redis.**
- **The research worker reaches nothing outside research.** It cannot read or write the security cache, the
  sign-in counters, signal de-duplication, live prices, the chart / AI caches or the API's GeckoTerminal share; it
  cannot listen to or announce signals, and it cannot list key names. The api cannot read or forge the research
  bus.

## Client inventory (every Redis client in the code)

| Client | Process | User | Commands / keys |
|---|---|---|---|
| `users._redis` (sign-in limiter) | api | api | MGET, MULTI/INCR/EXPIRE/EXEC, DEL on `rl:*` |
| `Cache` (`main.py`): chart, AI, gecko budget | api | api | GET, SET EX, INCR, EXPIRE on `chart:v1:*`, `ai:v2:*`, `gecko:*` |
| `live_prices` read | api | api | GET `livepx:*` |
| `ws.SignalHub._redis_loop` | api | api | SUBSCRIBE `alpha:signals` |
| `Cache` (`scanner_worker.py`) | worker | worker | GET/SET `sec:v2:*`; SET NX `sig:*`; `gecko:*`; PUBLISH `alpha:signals` |
| `live_prices.publish` | worker | worker | SET EX `livepx:*` |
| `Publisher` (`intel/remote.make_publisher` → `bus_from_settings`) | worker | worker | XADD / XLEN / XRANGE on `sirb:intel:capture`, `sirb:intel:tap`; GET `sirb:intel:control`; SET EX `sirb:intel:publisher:metrics` |
| `RedisBus` (`intel/worker._main`) | intel-worker | intel | XGROUP CREATE, XREADGROUP, XAUTOCLAIM, XPENDING, MULTI/XACK/XDEL/EXEC, XLEN, XRANGE, XREVRANGE on `sirb:intel:*`; SET EX heartbeat `sirb:intel:worker:hb:*`; GET / SET / DEL `sirb:intel:control`, GET `sirb:intel:publisher:metrics` |
| `Cache` (`intel/worker._main`): `SharedBudget` | intel-worker | intel | INCR, EXPIRE, GET on `intel:budget:<provider>:<minute>` |
| `Cache` (`intel/cli.py backfill-candles`): GeckoTerminal budget | intel-worker (one-off `docker compose run`) | intel | INCR, EXPIRE on `gecko:calls:*`; GET / SET EX `gecko:blocked` |
| redis healthcheck | redis | health | PING |

**Every client builds its URL with `Settings.redis_dsn()`.** When `REDIS_PASSWORD_FILE` is set, it puts
`REDIS_USERNAME` and the file's password into the URL, percent-encoded.

**When the file is set but missing, unreadable or empty**, `RedisCredentialsError` is raised:
- the sign-in limiter answers **503** (fail closed, `RATE_LIMIT_FAIL_CLOSED`, as when Redis is down);
- the caches fall back to memory (logged as an error);
- the WebSocket hub retries.

**A wrong password** gives Redis `WRONGPASS`, with the same results. **A missing ACL rule** shows up as `NOPERM`
in the logs, and CI checks that there are none.

**Research clients** (`feature/alpha-intelligence-v2`, after the merge of main at `69f9d72`):
- `bus_from_settings` and the research worker's bus use `Settings.redis_dsn()`; the worker's and the CLI's caches
  use `Cache(..., settings=s)`;
- the research worker gets its own secret (`redis_intel`, mounted as `/run/secrets/redis_password`) and
  `REDIS_USERNAME=intel`; `app.intel.worker_env` allows these two names and still refuses a plaintext
  `REDIS_PASSWORD`;
- unusable credentials: the **research worker refuses to start** (exit 78, `EX_CONFIG`, "refuses to start: Redis
  password file is empty / unreadable"); the **scanner turns the research hand-over off** (logged) and keeps
  scanning; the research caches would fall back to memory, but the worker has already stopped by then;
- a wrong password: every bus call gets `WRONGPASS`, nothing is consumed, and the worker keeps retrying. Its local
  health file is still written, so the **container** health check stays green. What does catch it: the Redis
  heartbeat key and the `publisher:scanner` row stop updating, so the host watchdog alerts after 8 minutes (where
  research is deployed); the scanner's stream backlog grows until the backlog cap drops (counted in its publisher
  metrics). The deploy check is `deploy/redis/intel_bus_smoke.sh`, which fails on the first missing heartbeat.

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
- `backend/tests/test_intel_redis_acl.py` (unit and static): the `intel` user's exact key patterns, no channel,
  `INTEL_CMDS` deny rules after the grants, only `worker` and `intel` on `sirb:intel:*`; the intel-worker's secret,
  user and networks; `make_secrets.sh`; `worker_env`; the bus DSN; fail closed in the bus, the scanner's publisher
  and the research worker.
- `deploy/redis/acl_smoke.sh` also checks the `intel` user: its consumer-group commands, heartbeat and budgets are
  allowed; `sec:*`, `rl:*`, `sig:*`, `livepx:*`, `chart:*`, `gecko:api:*`, PUBLISH, PUBSUB, SCAN, KEYS, FLUSHALL,
  CONFIG and ACL are refused; the api cannot read or write `sirb:intel:*`; a wrong intel password is refused and an
  empty intel password file stops the research worker with exit 78.
- `deploy/redis/intel_bus_smoke.sh` (live, CI compose-smoke): the scanner (user `worker`) publishes and writes its
  metrics; the research worker (user `intel`) consumes with a consumer group, survives a consumer crash (XAUTOCLAIM
  by another consumer, delivery count 2), acknowledges (nothing pending, the stream empty), reads the publisher
  metrics and finds its own live heartbeat; `--health` passes and its log has no NOPERM / WRONGPASS / refusal.
- CI also checks that no plaintext password appears in any container's config (`docker inspect`) or on the
  redis-server command line.

## Migration (one maintenance window; needs the owner's approval, like any deploy)

On the server, as root, in the checkout. **Run the backup block of the release runbook first.**

```bash
bash deploy/redis/make_secrets.sh          # ./secrets/redis_{api,worker,intel,health}.pw (0400; dir 0711); prints names only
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
docker compose up -d --force-recreate redis api worker intel-worker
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
