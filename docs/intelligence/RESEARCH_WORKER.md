# Research worker (Phase 7)

All research runs in its own OS process, the `intel-worker` compose service (`python -m app.intel.worker`). It has
its own event loop and its own database pool, and it holds no trading secret. The scanner's only research work is
a hand-over: it puts a capture or a discovery-tap batch on a bounded in-memory queue, and a background publisher
forwards it to Redis. Nothing from the research side can reach the live trader.

## Data path

```
scanner cycle ──put_nowait──▶ local queue (INTEL_BUS_LOCAL_QUEUE=64) ──▶ publisher ──XADD MAXLEN──▶ Redis streams
                                                                                        <prefix>:capture
                                                                                        <prefix>:tap
Redis streams ──XREADGROUP (group "research")──▶ intel-worker ──▶ research tables (intel_*) ──XACK
                 failures ×INTEL_BUS_MAX_RETRIES ──▶ <prefix>:dlq (bounded, INTEL_BUS_DLQ_MAX)
```

* **Never blocks the scanner.** A full local queue or a stream above `INTEL_BUS_MAX_BACKLOG` drops the message and
  counts it (`publisher.dropped_*`). Nothing is lost silently.
* **At-least-once, applied once.** Messages are acknowledged after the database commit. Writes are idempotent
  (unique keys plus `insert_ignore`), so a redelivered message changes nothing.
* **Dead consumers.** A pending message idle for `INTEL_BUS_CLAIM_IDLE_MS` is claimed by a live consumer.
* **Gaps are recorded.** Each message carries the producer's boot id (`epoch`) and a sequence number. The worker
  checkpoints (epoch, seq) per stream in `intel_job_checkpoints`, and a jump becomes a data-quality row.
* **Bounded.** Each stream is trimmed with `MAXLEN`. The dead-letter stream is bounded too.

## Jobs

Each engine (outcomes, Smart Money, early discovery, Alpha V2, retention) is a `Job` with an interval and an
enable flag. It runs under a database lease (`acquire_lease` / `release_lease`), so two workers never run the same
pass. The `intel_slot` semaphore runs one heavy pass at a time. Throttling skips a pass and records a
`research_throttled` data-quality row. That happens when the stream backlog exceeds `INTEL_WORKER_THROTTLE_BACKLOG`
or the research database ping is slower than `INTEL_WORKER_THROTTLE_DB_MS`.

**Pause and resume.** Setting the `<prefix>:control` key to `paused` (from the admin API) stops consumption and
every engine pass. Messages wait in the bounded streams, and the producer drops and counts anything above the bound.
The research dashboard shows the state, and the PostgreSQL/Redis test covers pause and resume.

**Feature-flag validation.** At start the worker logs combinations that run a job without the inputs it needs (for
example Alpha V2 without capture or outcomes) and flags that have no effect (`INTEL_QUOTES_ENABLED`). The same
warnings appear in the worker status and on the Alpha V2 tab. Validation reports problems; it never switches a
flag.

## Health

* **Heartbeat to Redis** `<prefix>:worker:hb:<consumer>` with a 3× TTL. The research dashboard reads it.
* **Heartbeat file** `INTEL_WORKER_HEALTH_FILE` (default `<tempdir>/sirb-intel-worker.hb`). The compose
  healthcheck runs `python -m app.intel.worker --health`. The file is written atomically: a private temp file in
  the same directory is renamed over the target. A rename replaces a symlink planted at that path instead of
  writing through it. This fixed bandit B108, which failed CI run 46959622293.
* **Database heartbeat** `worker:research` every sixth beat.

## Isolation from trading

* `app.intel.worker_env` builds the worker's settings from its own environment only, and makes every later
  `get_settings()` return them. Nothing reads `backend/.env`. It refuses to start if a forbidden variable is
  present (`*PRIVATE_KEY*`, `*ENCRYPTION_KEY*`, `*SECRET*`, API keys, passwords).
* In compose, the service gets only `DATABASE_URL`, `REDIS_URL`, `SOLANA_RPC_URL`, `LOG_LEVEL` and the `INTEL_*`
  flags. It runs with `read_only: true`, a tmpfs `/tmp`, cpus 1.0, mem 768 MB and 128 pids.
* **Least-privilege database role.** `deploy/postgres/intel_role.sql` creates `sirb_intel` with read access to the
  scanner tables it needs and write access only to `intel_%` tables. `tests/test_intel_pg.py` checks the denials:
  reading `users`, `withdrawals` or `user_sessions`; reading `trading_accounts.key_enc`; inserting into `signals`;
  dropping a research table; creating a table. It also checks that the role can read and write the research tables,
  the Alpha V2 tables included.
* `tests/test_intel_isolation.py` fails if a research module or a research API router imports trading code or
  creates a trading `Signal`.

## Settings

`INTEL_WORKER_MODE` (remote), `INTEL_BUS_PREFIX`, `INTEL_BUS_MAX_BACKLOG` (2000), `INTEL_BUS_LOCAL_QUEUE` (64),
`INTEL_BUS_MAX_RETRIES` (5), `INTEL_BUS_CLAIM_IDLE_MS` (60000), `INTEL_BUS_DLQ_MAX` (1000), `INTEL_BUS_TAP_BATCH`
(500), `INTEL_BUS_TAP_SECONDS` (1.0), `INTEL_WORKER_HEARTBEAT_S` (10), `INTEL_WORKER_HEALTH_FILE`,
`INTEL_WORKER_THROTTLE_BACKLOG` (500), `INTEL_WORKER_THROTTLE_DB_MS` (250).

Tracker-trade hand-over (scanner side, off by default; see V1_V2_PAPER_SHADOW.md): `INTEL_TRADES_HANDOVER_ENABLED`
(false), `INTEL_BUS_TRADES_SECONDS` (30), `INTEL_BUS_TRADES_BATCH` (200), `INTEL_BUS_TRADES_BACKFILL_HOURS` (6).

## Measured isolation

See [PERFORMANCE_OPTIMIZATION.md](PERFORMANCE_OPTIMIZATION.md#phase-7-research-worker-process): the isolation
benchmark compares research on the scanner loop with research in the worker process, on the same workload.
