# Single-VPS research stack: deployment runbook (Stages A–G)

**Nothing here has been run on the VPS.** Each stage starts only with the owner's written approval for that stage,
and only when the previous stage's gates have passed. Approvals do not carry over from one stage to the next.
Every command below is for the research project `sirb-research`. The only production-side steps are the Stage B
exporter and the Stage D hand-over, and both are marked as such.

Throughout, `$R` stands for the research checkout (a second clone at the branch's commit, for example
`/opt/sirb-research`). Production's checkout at `/opt/alpha-scanner` is not used, except for reading at Stage B.

```bash
R=/opt/sirb-research
C="docker compose -p sirb-research -f docker-compose.research.yml -f docker-compose.research.slice.yml --env-file .env.research"
```

## Common commands

| Purpose | Command (from `$R`) |
|---|---|
| Start (or apply a change) | `$C up -d --build --wait` |
| Stop research, keep its data | `$C stop` |
| Pause research without stopping containers | `$C exec -T research-redis sh -c 'REDISCLI_AUTH="$(cat /run/secrets/redis_guard)" redis-cli --no-auth-warning --user guard SET sirb:intel:control paused'` (resume: `DEL sirb:intel:control`) |
| Change profile | edit `INTEL_RESEARCH_PROFILE` in `.env.research`, then `$C up -d intel-worker research-guard` |
| Status | `$C ps` and `docker stats --no-stream $(docker ps -q --filter label=com.docker.compose.project=sirb-research)` |
| Guard decision | `$C exec -T research-redis sh -c 'REDISCLI_AUTH="$(cat /run/secrets/redis_guard)" redis-cli --no-auth-warning --user guard GET sirb:intel:guard' \| python3 -m json.tool` |
| Guard history | `$C exec -T research-postgres psql -U research -d research -c "select observed_at, kind, detail->>'from' f, detail->>'level' l, detail->'reasons' r from intel_data_quality_events where kind in ('guard_transition','research_skipped','producer_dropped','transport_gap') order by observed_at desc limit 30"` |
| Host pressure | `cat /proc/pressure/{cpu,memory,io}; free -m; df -h /var/lib/docker; vmstat 5 3` |
| Slice usage | `systemctl status sirb-research.slice --no-pager; systemd-cgtop -1 --depth=1 \| grep -E 'sirb\|system.slice'` |
| Storage | `$C exec -T research-postgres psql -U research -d research -c "select pg_size_pretty(pg_database_size('research')), (select pg_size_pretty(sum(size)) from pg_ls_waldir())"` |
| Logs | `$C logs --tail 100 research-guard intel-worker` |
| Read-only checks | `P=sirb-research bash deploy/research/stack_smoke.sh checks` |
| Research-only rollback | [SINGLE_VPS_ROLLBACK_PLAN.md](SINGLE_VPS_ROLLBACK_PLAN.md) |

`deploy/research/stack_smoke.sh drills` kills research containers and writes a fake telemetry file. It is for CI
and for Stage A's empty stack only. **Never** point it at `alpha-scanner`; the script refuses that project name.

---

## Stage A: install the research stack, profile OFF (no production change)

**Approval A.** No production file, container, database or network is touched.

Preconditions (read-only, on the host):

```bash
docker info --format '{{.CgroupDriver}} {{.CgroupVersion}}'    # need: systemd 2
ls /proc/pressure/                                             # need: cpu io memory
docker system df; df -h /var/lib/docker                        # need: ≥ 20 GB free after the build
free -m; cat /proc/pressure/memory                             # record the production-only baseline
```

Install:

```bash
sudo git clone --branch feature/intel-single-vps <repo> $R && cd $R && git rev-parse HEAD
sudo install -m 644 deploy/research/sirb-research.slice /etc/systemd/system/ && sudo systemctl daemon-reload
sudo install -d -m 755 /var/lib/sirb-research/telemetry
sudo bash deploy/research/make_secrets.sh             # ./secrets-research, .env.research (profile off)
grep -E '^INTEL_RESEARCH_PROFILE=off$' .env.research   # must print the line
$C config > /tmp/research.yml && python3 deploy/research/research_preflight.py /tmp/research.yml   # must print OK
# build inside the slice with a 0.5 CPU / 1 GB cap (BuildKit would build outside it), then start without building
DOCKER_BUILDKIT=0 docker build --cgroup-parent sirb-research.slice --cpu-shares 128 --cpu-period 100000   --cpu-quota 50000 --memory 1g --memory-swap 1g -t sirb-research-intel-worker:latest backend
for s in research-guard research-init; do docker tag sirb-research-intel-worker:latest sirb-research-$s:latest; done
$C up -d --no-build --wait
P=sirb-research bash deploy/research/stack_smoke.sh checks
```

The research copy needs only the research compose files: remove `docker-compose.yml` and
`docker-compose.staging.yml` from `$R`, so that no plain `docker compose up` there can start a second scanner.

**Stage A as run on 2026-12-04 (17:12–17:30Z):**
- The build took 87 s. Even with the caps, host CPU PSI `some` rose from about 11 % to 60 % and memory PSI to
  4.5 % while it ran, because layer extraction and commits happen in `dockerd`, outside the slice. Build in a
  quiet hour.
- At OFF, the slice used 4.7 % of one vCPU, against the < 1 % estimate. The worker's Python health check (every
  30 s) accounted for about 3.2 points of that. Fixed afterwards: the research worker's health check now reads the
  heartbeat file's age with the shell (`stat`, ≤ 35 s, the same limit as `--health`).

**Gates A** (24 h at OFF; compare with the production-only baseline taken just before the install):

| Gate | Pass |
|---|---|
| Preflight and `stack_smoke.sh checks` | OK |
| Guard level | PAUSE with `prod telemetry missing` (no exporter yet). This is the expected fail-safe state. |
| Research containers | running; restarts 0; total RSS < 500 MB (`docker stats`) |
| Production | scanner cycle p95 (`scanner_runs`, 24 h) within the 7-day range; API `/healthz` unchanged; no production restart |
| Host | PSI memory some avg60 not above the baseline + 2 points; MemAvailable ≥ 2.5 GB; swap not growing by more than 100 MB/day |
| Disk | research volume < 100 MB; image and build cache growth recorded |

## Stage B: host telemetry exporter (production-side proposal: read-only probes)

**Approval B.** This adds a host systemd timer that reads production state (see
[SINGLE_VPS_ARCHITECTURE.md](SINGLE_VPS_ARCHITECTURE.md#production-side-proposals-none-applied-each-needs-its-stages-approval)).
It changes no production container or setting.

```bash
sudo install -m 644 $R/deploy/research/sirb-research-telemetry.service $R/deploy/research/sirb-research-telemetry.timer /etc/systemd/system/
sudo sed -i "s#/opt/alpha-scanner/deploy/research#$R/deploy/research#" /etc/systemd/system/sirb-research-telemetry.service
sudo systemctl daemon-reload && sudo systemctl enable --now sirb-research-telemetry.timer
sleep 40 && python3 -m json.tool /var/lib/sirb-research/telemetry/prod.json
```

**Gates B** (24 h; research still OFF):

| Gate | Pass |
|---|---|
| Every `prod_*` metric present (`errors` empty) | yes, every sample |
| Exporter cost | `systemctl show sirb-research-telemetry.service -p CPUUsageNSec` / runs ≤ 0.6 s of CPU per run (≈ 2 % of one vCPU at 30 s) |
| Production | as Gate A; PostgreSQL `pg_stat_activity` shows the exporter's `select` finishing in < 50 ms |
| Guard | leaves PAUSE once telemetry is fresh (the profile is still OFF, so nothing runs) |
| Stale drill | stop the timer for 3 min (`systemctl stop sirb-research-telemetry.timer`): guard → PAUSE with `prod telemetry … old`; restart it |

## Stage C: profile MINIMAL without inflow (protection drills on the real host)

**Approval C.** Research gets its profile but no production data yet. This measures the guard's behaviour and
the research stack's own footprint on the real kernel.

```bash
sed -i 's/^INTEL_RESEARCH_PROFILE=.*/INTEL_RESEARCH_PROFILE=minimal/' .env.research
$C config > /tmp/research.yml && python3 deploy/research/research_preflight.py /tmp/research.yml   # WARN: minimal
$C up -d intel-worker research-guard
```

Drills, research only, each followed by its expected result:

- `$C stop research-guard`: within 60 s the worker status shows `guard.level=PAUSE, fail_safe=true`. Then
  `$C start research-guard`.
- `sudo kill -9 $(docker inspect -f '{{.State.Pid}}' $($C ps -q intel-worker))` (a crash: `docker kill` would
  count as a manual stop and suppress the restart policy): restarted, healthy; the guard's
  `research_restarts_delta` causes SHED.
- Pause and resume (the control key): the worker pauses within 1 s.

**Gates C:** the drills behave as described. The research stack's CPU (slice) is < 5 % of one vCPU averaged over
24 h. Production is as in Gate A. The production-side review of provider 429s for the last 7 days (from
production logs, by the owner) shows headroom for the allocations in [PROVIDER_BUDGETS.md](PROVIDER_BUDGETS.md).

## Stage D: production hand-over, MINIMAL (production change: proposal)

**Approval D.** This is the first change to production.

1. Deploy the research publisher to production (the intel branch code; a separate release with its own approval
   and rollback).
2. In production's `backend/.env`, set:
   - `INTEL_CAPTURE_ENABLED=true` and `INTEL_WORKER_MODE=remote` (hand-over only);
   - `INTEL_BUS_MAX_BACKLOG=100`;
   - `INTEL_DISCOVERY_ENABLED=false`.

   Production's own `intel-worker` stays stopped (`docker compose stop intel-worker`).
3. Give the relay its production credential, then start it:

```bash
sudo install -m 0400 -o 10001 -g 10001 /opt/alpha-scanner/secrets/redis_intel.pw $R/secrets-research/prod_redis_relay.pw
H="$C -f docker-compose.research.handoff.yml"
$H config > /tmp/research.yml && python3 deploy/research/research_preflight.py /tmp/research.yml --handoff
$H up -d research-relay
```

**Gates D** (7 days):

| Gate | Pass |
|---|---|
| Scanner cycle p95 | paired measurement against the 7 days before D: ≤ 5 % worse (median of daily ratios) |
| Hand-over | the publisher metrics `handover_us.p95` < 1 ms |
| Production Redis | memory growth < 20 MB |
| Production database | query p95 ≤ 2× (from `pg_stat_statements` if enabled, otherwise the exporter's round trip) |
| No silent loss | for every day, `producer_dropped` + `transport_gap` rows explain every missing sequence number (`intel_job_checkpoints` `worker:bus:capture`) |
| Guard | ≥ 95 % of samples at NORMAL; every other level has a recorded reason |
| Quota | no 429 in production logs attributable to the research allocations |
| Restarts and OOM | 0 production restarts; 0 research OOM |
| Storage | the research database is growing along the MINIMAL projection (about 0.2 GB/day before retention) |

## Stage E: MINIMAL with outcomes confirmed, 14 days

**Approval E.** No configuration change; this is a longer observation of Stage D, until retention reaches steady
state (7-day snapshots).

**Gates E:**

- research storage is flat at about 2.6 GB ±30 % (53 % of the budget, below SHED);
- outcome rows have a `DATA_UNAVAILABLE` share below 20 %, and `outcome_unconfirmed_absent` stays below 2 % of
  priced tokens;
- the Stage D gates still hold.

## Stage F: BALANCED (Smart Money without RPC sync; early discovery)

**Approval F.** Early discovery needs the discovery tap in the hand-over. That is a production change: set
`INTEL_DISCOVERY_ENABLED=true` in production's `backend/.env`.

```bash
sed -i 's/^INTEL_RESEARCH_PROFILE=.*/INTEL_RESEARCH_PROFILE=balanced/' .env.research && $C up -d intel-worker research-guard
```

**Gates F** (14 days):

- the Stage D gates still hold;
- the tap's drops and gaps are recorded with windows;
- the measured Smart Money and early-discovery table sizes replace the estimates in the resource budget, and the
  projected steady state is still below 70 % of the 5 GB budget;
- the guard is at NORMAL ≥ 90 % of the time.

If not, return to MINIMAL.

## Stage G: EXTENDED (Alpha V2 shadow evaluation, bounded backtests)

**Approval G. Not recommended on this host:** the storage projection is about 88 % of the budget, which means
ESSENTIAL. Proceed only if the owner raises the storage budget or moves research to its own host
(`RESEARCH_VPS_PLAN.md`).

**Gates G:** as Stage F, and no ESSENTIAL or PAUSE caused by storage within 30 days.

---

## Never, at any stage

- Run `stack_smoke.sh drills` against production, or put a research container on production's networks other
  than the Stage D relay.
- Copy production data or backups into the research database (`research_init` refuses user or trading rows).
- Give any research container a production key, the Docker socket, a published port or extra capabilities.
- Enable quotes, wallet RPC sync, or anything that trades.
- Make any claim about signal accuracy from these stages. They measure cost and safety, not edge.
