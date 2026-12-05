# Redis: exposure, residual risk without authentication, and the authentication plan

## Exposure today (PR #4)

**PR #4 change:** Redis runs with `--protected-mode no` and no password, as production does today on f681301.
The earlier `--protected-mode yes` refused the api and worker containers (CI compose-smoke run 47119141245).

| Question | Answer | Evidence |
|---|---|---|
| Published port? | **No.** The `redis` service has no `ports:`. | `docker-compose.yml`. Read-only inspection 2026-12-03: the container shows `6379/tcp` (exposed inside Docker only), and `ss -tln` on the host lists no 6379 listener. |
| Public exposure? | **No.** Nothing on the host listens on 6379, and the firewall admits only 22, 80 and 443. | inspection 2026-12-03 (`ss -tln`, `ufw status`) |
| Who can connect? | Any container on the compose network `alpha-scanner_default`: api, worker, dashboard and postgres; intel-worker on the intelligence branch. | `docker-compose.yml` (default network) |
| Clients that need it | api, worker, intel-worker | code (below) |
| **Unnecessary access** | **dashboard** (Next.js) and **postgres** share the network but never use Redis. Redis itself has outbound internet access it does not need. | follow-up R2 below |
| Persistence | None (`--save ""`, `--appendonly no`). A restart empties it. | `docker-compose.yml` |

## Residual risk (no authentication)

Redis trusts **any process that can reach it on the compose network**. That matters only after one of the other
containers is already compromised: a remote code execution in api, worker, dashboard or intel-worker, or a
malicious dependency. Such an attacker could then:

1. **Reset the sign-in, TOTP and password-confirmation attempt limits** (SEC-03/04). This makes brute force of
   passwords and 2FA codes cheaper. Passwords stay hashed, and TOTP still needs the secret.
2. **Inject or forge live signals** on the WebSocket pub/sub (`ws.py`). These are shown on the dashboard. Trading
   does **not** act on Redis signals: the engine re-checks the database and the scanner (fail closed).
3. **Poison cached provider answers** (`cache.py`).
   - **Token security reports** (`scanner_worker.security_for`, key `sec:v2:<chain>:<mint>`, from RugCheck and
     GoPlus) are read from Redis before the providers are asked. A forged "clean" report could let the scanner
     score a honeypot or a mint-authority coin as safe. The live copy engine's scanner check (security rules and
     Alpha Score ≥ 70) would then pass, and a **real-money buy** could follow. The tx guard, H1 and the quote
     check bound the swap itself, not the choice of coin.
   - **GeckoTerminal candles and the `/live` page prices** (`livepx:*`) are display only. Trading prices come from
     Jupiter and the chain.
4. **Tamper with the research bus** (intelligence branch). Research is shadow-only and never trades.
5. **Flush everything** (`FLUSHALL`): limits reset, cache cold. With `RATE_LIMIT_FAIL_CLOSED`, a Redis outage
   means 503, not open access.

Redis holds **no wallet keys, no passwords and no sessions**. Sessions are in PostgreSQL.

- **api or worker compromised:** that already reaches the database and the keys in memory, which is far worse.
- **The real gain from a password:** a compromise of the **dashboard** (the least trusted, internet-facing Next.js
  server) or of a research container must not be able to forge security reports that steer real-money buys.

The added risk is rated **Low to Medium**: it needs another container compromised first, but the impact reaches
trading.

**Interim:** keep the dashboard and research images minimal and patched (npm audit runs in CI). The network split
(step 4) removes the dashboard's path to Redis even before a password exists, so it is the first thing to do.

## Authentication remediation plan (separate PR, after the release)

### Every Redis client

| Client | Where | Connects with |
|---|---|---|
| api: response cache | `app/main.py` → `Cache(settings.redis_url)` | `REDIS_URL` |
| api: sign-in / TOTP / confirm attempt limits | `app/users.py::_redis` | `REDIS_URL` |
| api: WebSocket signal hub | `app/ws.py::_redis_loop` | `REDIS_URL` |
| worker: scanner cache, signal publish | `app/scanner_worker.py` → `Cache` | `REDIS_URL` |
| worker: live price cache | `app/live_prices.py` | `REDIS_URL` |
| intel-worker: research bus, cache | `app/intel/bus.py::RedisBus`, `app/intel/worker.py` | `REDIS_URL` |
| intel CLI | `app/intel/cli.py` | `REDIS_URL` |
| intel remote hand-over (scanner side) | `app/intel/remote.py`, `app/intel/bus.py::from_settings` | `REDIS_URL` |
| Redis healthcheck | `docker-compose.yml` `redis-cli ping` | must authenticate |
| compose-smoke CI job | `.github/workflows/ci.yml` | must use the password |
| CI unit / integration tests | GitHub service container (no password) | unchanged |
| staging | `docker-compose.staging.yml`, `stage_a_preflight.py` (parses the host; the password is ignored and never printed) | staging's own password |

Every Python client uses `redis.asyncio.from_url`, so a URL of the form `redis://user:password@redis:6379/0` works
with no code change.

### Steps (order: network split first, it needs no secret)

1. **Secret.** Add `REDIS_PASSWORD` to the compose `.env` (root-owned, mode 600). Never commit it, and keep it
   out of `backend/.env` so it does not travel with the app config.
2. **Compose:**
   - `redis`:
     `command: ["sh","-c","exec redis-server --save '' --appendonly no --protected-mode yes --requirepass \"$$REDIS_PASSWORD\""]`,
     with `environment: {REDIS_PASSWORD: ${REDIS_PASSWORD:?set REDIS_PASSWORD}}`.
   - Healthcheck: `["CMD-SHELL", "REDISCLI_AUTH=\"$$REDIS_PASSWORD\" redis-cli ping | grep -q PONG"]`. The
     password goes through the environment, never on the command line.
   - `x-backend-env` and intel-worker:
     `REDIS_URL: redis://:${REDIS_PASSWORD:?set REDIS_PASSWORD}@redis:6379/0`.
   - With a password set, protected mode can be on again.
3. **Least privilege, optional second step:** Redis 7 ACL users instead of one password.
   - `api` gets `~cache:* ~rl:* &signals`.
   - `worker` gets `~cache:* &signals`.
   - `intel` gets `~intel:*`.
   - `default` is off.

   This needs the actual key prefixes listed first: audit `cache.py`, `users.py` and `bus.py`. An ACL file is
   mounted read-only.
4. **Network:** put `redis` and `postgres` on an `internal: true` backend network, and api, worker and dashboard on
   a frontend network.
   - dashboard loses access to Redis and Postgres.
   - Redis loses outbound internet.
   - Use separate networks, because only api needs both and the dashboard needs neither.
5. **Tests:**
   - compose-smoke sets `REDIS_PASSWORD`.
   - It asserts that an unauthenticated `redis-cli -h redis ping` gets `NOAUTH`, that api reaches Redis, and that
     the healthcheck turns healthy.
   - Preflight: `REDIS_URL` must carry a password in staging, as a warning first and a failure later.
6. **Rollout:**
   - Staging first.
   - Then production. That needs approval: it is a production config change and a restart of
     redis, api, worker and intel-worker.
   - Redis has no persistence, so the restart empties it: the rate-limit counters reset and the cache goes cold.
     That is acceptable. Do it outside trading peaks.
7. **Rollback:** remove the password from `.env` and compose, then `up -d`.

**Not in the release.** This is its own PR, reviewed and approved separately.
