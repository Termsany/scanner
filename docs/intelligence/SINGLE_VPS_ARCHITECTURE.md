# Single-VPS research stack: architecture

**Status: implemented on `feature/intel-single-vps`, tested in CI, NOT deployed.** Every production-side item
below is a proposal that needs the owner's approval at its own stage
([SINGLE_VPS_DEPLOYMENT_RUNBOOK.md](SINGLE_VPS_DEPLOYMENT_RUNBOOK.md)).

## Goal

Run Alpha Intelligence V2 research on the **production VPS** (2 vCPU, 7.9 GB RAM, about 3.1 GB available,
1.9–2.0 GB swap in use, 32–33 GB disk free) without measurably slowing the scanner, the API or trading. Research
must be the first thing to give way under any pressure, and must stop itself when it cannot see the host.

## Components reused (not rebuilt)

| Existing component | How it is used here |
|---|---|
| `app.intel.worker.ResearchWorker` (bus consumption, jobs, heartbeat, pause, throttling, health gates) | The research stack's worker. It now also obeys the guard decision. |
| `app.intel.bus` (bounded Redis Streams, epochs and sequence numbers, gap detection, DLQ, at-least-once delivery) | Unchanged. The relay copies envelopes byte for byte, so gap detection works end to end. |
| `app.intel.remote` / `Publisher` metrics | Production side of the hand-over (Stage D proposal). The relay copies the metrics key for the guard. |
| `app.intel.resources` (CPU budget, nice, memory soft limit) | Profiles map to `lean` (MINIMAL) or `balanced` (BALANCED, EXTENDED). The guard scales the CPU budget by level. |
| `app.intel.health` (research-only health gates) | Still evaluated inside the worker. |
| `app.intel.worker_env` (secret isolation) | Every research process (worker, guard, relay, init) runs this check. |
| `deploy/redis/start.sh` pattern (ACL users from secret files, hashes only) | `deploy/research/redis_start.sh`: the same pattern for the research stack's own Redis. |
| `bench/isolation_bench.py`, `bench/isolation_worker.py` | `bench/single_vps_bench.py` reuses the scanner workload and the worker process. |
| Staging compose, Stage A preflight, `acl_smoke.sh`, `intel_bus_smoke.sh` | Patterns reused in `research_preflight.py` and `stack_smoke.sh`. The staging files are unchanged. |
| Retention (`app.intel.retention`) | Unchanged code; the profiles set shorter windows. |

## Layout on the host

```
                        production (compose project alpha-scanner, unchanged)
 ┌──────────────────────────────────────────────────────────────────────────────────────────┐
 │ api · worker (scanner, Publisher*) · dashboard · postgres · redis (ACL)   net: data, edge │
 └──────────────────────────────────────────────────────────────────────────────────────────┘
        │ (Stage D*) hand-over streams sirb:intel:capture / :tap         ▲ read-only probes (Stage B*)
        ▼ ACL user intel, research keys only                             │ host exporter (systemd timer,
 ┌──────────────┐                                                       │ outside Docker) -> prod.json
 │ research-relay│ the ONLY research container on prod's data network   │
 └──────┬───────┘                                                       │
        ▼                                                               │
 research stack (compose project sirb-research, slice sirb-research.slice*: 0.75 vCPU, 1280 MB, IO weight 10)
 ┌──────────────────────────────────────────────────────────────────────────────────────────┐
 │ research-redis (ACL, 64 MB, noeviction)   research-postgres (64 MB buffers, 16 conns)     │
 │ research-guard (reads /proc, statvfs, prod.json read-only) ── publishes sirb:intel:guard  │
 │ intel-worker (profile OFF by default; obeys the guard; egress to providers only)          │
 │ net: research-data (internal), research-egress (worker only)                              │
 └──────────────────────────────────────────────────────────────────────────────────────────┘
 * = production-side or host-side proposal, owner approval at its stage
```

## Isolation (enforced, and checked by `deploy/research/research_preflight.py` and CI)

| Property | How |
|---|---|
| Separate project | `name: sirb-research`; never combined with `docker-compose.yml` |
| Own data | its own `research-postgres` (volume `research-pgdata`) and `research-redis`; `research_init` refuses a database that holds user or trading rows |
| Own credentials | `./secrets-research/*.pw` and `.env.research` (both git-ignored); never production's `./secrets` |
| Networks | `research-data` is internal (no route out). Only the worker has `research-egress`. No research container is on production's networks, except the Stage D relay. |
| No public ports | no `ports:` anywhere (preflight fails on one) |
| No production keys or user records | the worker and the other research processes refuse trading or admin secrets (`worker_env`); the preflight fails on any key-like variable |
| No trading | no executor, no signer, no key; `LIVE_MODE` and `ETH_TRADER_MODE` may not appear |
| Least privilege | `cap_drop: ALL`; `no-new-privileges`; read-only root; tmpfs with size limits; `pids_limit`. Postgres and Redis keep only the capabilities their entrypoints need to fix file ownership and drop to their own user. |
| No Docker socket | nothing mounts it. Restart and OOM counts come from the host exporter instead. |
| CPU | per container `cpus` (worker 0.5); `cpu_shares: 128` (production keeps 1024, so it wins every contention 8 to 1); aggregate 0.75 vCPU via the slice |
| Memory | per container `mem_limit` with `memswap_limit` equal to it (research never swaps); `oom_score_adj: 800` (the kernel kills research first); aggregate 1280 MB via the slice |
| IO | slice `IOWeight=10` (production default 100). This needs the IO controller; it is a weight, not a cap. |
| Logs | `local` driver, 3 × 10 MB per service |

## The guard (`app.intel.guard`, `app.intel.guard_service`)

Every 15 s the guard reads:

- **host pressure** (PSI cpu, memory and io; MemAvailable; disk free), without privileges: inside a container on
  cgroup v2, `/proc/pressure/*` and `/proc/meminfo` are host-wide;
- **production telemetry** from `/telemetry/prod.json`, a read-only bind mount written by the host exporter:
  PostgreSQL and Redis round trips, API latency, scanner cycle p95 against its 24 h baseline, age of the last
  scanner cycle, and restart and OOM counters for both projects;
- **research** state: storage share of the 5 GB budget, stream depth and oldest entry, provider quota share.

It turns these into a level: **NORMAL → SHED → ESSENTIAL → PAUSE**.

| Level | Workloads allowed (within the profile) | CPU budget |
|---|---|---|
| NORMAL | everything the profile allows | 100 % of the profile's quota |
| SHED | capture, gaps, outcomes, maintenance | 50 % |
| ESSENTIAL | capture, gaps, maintenance (retention) | 25 % |
| PAUSE | gap and skip records only | minimum |

- **Escalation is immediate.**
- **Recovery** goes one level at a time, after a 300 s cooldown and 4 calmer samples in a row.
- **Hysteresis:** a rule stays latched until its value is back past threshold × 0.8 (for "lower is worse"
  rules, threshold / 0.8).
- **Flapping:** more than 6 level changes in an hour holds the level for 30 minutes.
- **Fail safe:**
  - a required metric that is missing pauses research, and so does a telemetry source older than 120 s;
  - if the guard dies, its published decision expires after 45 s, and the worker treats a missing or stale
    decision (over 60 s old) as PAUSE;
  - if the research Redis is down, the worker pauses.

Thresholds are listed in [SINGLE_VPS_RESOURCE_BUDGET.md](SINGLE_VPS_RESOURCE_BUDGET.md#throttle-thresholds).

The guard changes nothing outside research. It has no route to production's database or Redis.

## Profiles (`INTEL_RESEARCH_PROFILE`, default `off`)

| Profile | Workloads (by priority) | Worker resources | Main settings |
|---|---|---|---|
| OFF | none; the containers idle | `lean` | every research flag off |
| MINIMAL | 1 capture, 2 gaps, 3 outcomes | `lean`: 0.25 core in-process, nice 19, 1 DB session | 300 candidates per capture; DexScreener 20/min; snapshots 7 d; events and outcomes 120 d |
| BALANCED | + 4 Smart Money (no RPC sync), 5 early discovery | `balanced`: 0.5 core, nice 10 | ticks ≤ 300/min, raw 6 h, bars 7 d; snapshots 5 d |
| EXTENDED | + 6 Alpha V2 (no quotes), 7 backtests | `balanced` | 30 Alpha V2 tokens per pass, sample rate 0.1, evaluations 7 d |

The profile is authoritative in the research stack. It sets every `INTEL_*_ENABLED` flag, so a flag left in an
env file cannot widen it. No profile enables quotes, wallet RPC sync, or anything that trades.

## Never dropped silently

- The hand-over is bounded at every hop: the scanner's local queue, production's stream, the relay's research
  backlog (200 capture and 300 tap messages), and research Redis at 64 MB with `noeviction`.
- A full hop applies backpressure upstream, and the producer drops and **counts**. The next message carries
  `dropped_before`, and sequence numbers expose any other loss. The worker writes a `producer_dropped` or
  `transport_gap` row with the time window.
- Every guard level change is written as a `guard_transition` row, and the current state as a `guard_state` row
  every 10 minutes.
- Every postponed job or stream is counted per workload and written once a minute as `research_skipped`.
- Missing data is never a negative outcome:
  - a horizon with no price is `DATA_UNAVAILABLE`;
  - a token that a batch answer omits counts as "not present" only after a confirming second ask;
  - if that ask is refused or fails, nothing is written for the token and `outcome_unconfirmed_absent` is
    recorded.

## Decision: a second scanner, or a read-only hand-over from production?

**Hand-over. No second scanner.**

| | Second scanner in the research stack | Read-only hand-over (chosen) |
|---|---|---|
| Provider quotas | Doubles DexScreener, GeckoTerminal, RPC and Birdeye calls **from the same IP**, plus a second PumpPortal socket. This directly threatens production's quotas. | Zero extra provider calls for capture. |
| CPU and RAM | A second full scanner loop, about 300 MB and a large share of a core on a 2-vCPU host | The relay: about 1 % of a core, 128 MB cap |
| Point-in-time fidelity | Sees different candidates at different times than production does. The research question is about what production saw. | Exactly what production's scanner evaluated, at the moment it did |
| Production change | none | Production must run the hand-over publisher (Stage D proposal) |
| Risk to production | quota exhaustion and CPU contention, both continuous | a bounded deque append (about 13–23 µs, measured) plus Redis stream writes bounded by `INTEL_BUS_MAX_BACKLOG` |

Until Stage D, the stack runs with profile OFF, or with a profile but no inflow. That proves isolation and the
guard on the real host before any production change.

## Production-side proposals (none applied; each needs its stage's approval)

1. **Host exporter** (Stage B): `deploy/research/prod_telemetry.py` with a systemd service and a 30 s timer.
   - Read-only probes: `select 1` timed by psql, a `scanner_runs` percentile query, a PING as Redis's `health`
     user, `GET /healthz` on loopback, one `docker inspect` call, and cgroup `memory.events`.
   - It runs as root outside Docker, like the existing watchdog, at `Nice=10`, with `CPUQuota=20%` and
     `MemoryMax=64M`.
   - It writes only `/var/lib/sirb-research/telemetry/prod.json`.
2. **Hand-over** (Stage D):
   - deploy the research publisher in production's scanner (it already exists on the intel branch; it is not on
     `main`);
   - set `INTEL_CAPTURE_ENABLED=true` in production's `backend/.env`. The scanner side only hands over; no
     research runs in production;
   - lower production's `INTEL_BUS_MAX_BACKLOG` to **100** (from 2,000). This bounds production Redis memory at
     roughly 5–10 MB of compressed captures.
3. **Narrower relay ACL user** (Stage D, recommended over reusing `intel`). In production's
   `deploy/redis/start.sh`:
   `--user relay on "#$RELAY" resetkeys resetchannels -@all +@connection +xreadgroup +xack +xdel +xgroup|create +xautoclaim +xpending +xlen +xrange +get +ping "~sirb:intel:capture" "~sirb:intel:tap" "~sirb:intel:publisher:metrics"`,
   with a new compose secret `redis_relay`. Until then the relay uses the existing `intel` user (research keys
   only, no pub/sub, no admin).
4. **Do not run** production's own `intel-worker` service. With the research stack in place it would be a second
   consumer of the same streams.

## Known limits

- **cgroup v2 and Docker's systemd cgroup driver** are needed for the slice (`docker info | grep -i cgroup`). Without
  them the per-container limits still apply, but there is no aggregate cap. The runbook's Stage A gate checks this.
- **PSI must exist** (`/proc/pressure/cpu`). Without it the guard keeps research paused for good; that is fail
  safe, not a silent pass.
- **IO weight** needs the IO controller and a scheduler that honours weights. Many VPS disks use `none` or
  `mq-deadline`, where the weight has no effect. IO pressure is then bounded only by the guard's `psi_io_*` rules.
- **CPU steal** (10–13 % measured on this VPS earlier) adds noise to every latency figure. The guard reacts to
  `psi_cpu`, which includes steal-induced waiting.
- **A wrong research Redis password** behaves like the known intel issue in production: the container stays up
  with a fresh health file. Here the guard decision is then missing, so the worker stays **paused**, never running
  unwatched. The smoke checks read the decision key to catch it.
