# Single-VPS research stack: rollback plan

Research-only rollback. None of these steps touches production's containers, database or settings, except where
a step is marked **production**. That is needed only to undo the Stage B exporter or the Stage D hand-over, and
each such step was itself a separately approved change.

From the research checkout:

```bash
cd /opt/sirb-research
C="docker compose -p sirb-research -f docker-compose.research.yml -f docker-compose.research.slice.yml --env-file .env.research"
```

## Levels, from lightest to complete

| Level | When | Commands | Effect | Data |
|---|---|---|---|---|
| R0: pause | anything unexplained; the first reflex | `$C exec -T research-redis sh -c 'REDISCLI_AUTH="$(cat /run/secrets/redis_guard)" redis-cli --no-auth-warning --user guard SET sirb:intel:control paused'` | the worker stops consuming and running jobs within 1 s; the containers stay up | kept; the hand-over backs up into bounded streams, then counted drops and gaps |
| R1: profile OFF | research costs too much at its profile | `sed -i 's/^INTEL_RESEARCH_PROFILE=.*/INTEL_RESEARCH_PROFILE=off/' .env.research && $C up -d intel-worker research-guard` | no research work at all | kept |
| R2: stop the research stack | production is under pressure and research is suspected | `$C stop` (with the relay: add `-f docker-compose.research.handoff.yml`) | research processes exit; its CPU and memory are released; production unaffected | kept (volume) |
| R3: stop the hand-over (**production**) | a Stage D hand-over problem | in production `backend/.env`: `INTEL_CAPTURE_ENABLED=false`, `INTEL_DISCOVERY_ENABLED=false`, then `docker compose up -d worker` in `/opt/alpha-scanner` (a scanner restart, owner approval). Then `$C -f docker-compose.research.handoff.yml stop research-relay` and in production Redis `DEL sirb:intel:capture sirb:intel:tap` as an admin | the scanner stops handing over; production returns to the pre-D state | research data kept |
| R4: remove the exporter (**production host**) | the Stage B exporter is suspected | `sudo systemctl disable --now sirb-research-telemetry.timer && sudo rm /etc/systemd/system/sirb-research-telemetry.{service,timer} && sudo systemctl daemon-reload` | no more probes; the guard then pauses research (stale) | kept |
| R5: remove the research stack | research ends on this host | `$C down` (keeps the volume) or `$C down -v` (**deletes the research database**, owner confirmation); then `sudo rm /etc/systemd/system/sirb-research.slice && sudo systemctl daemon-reload`; `sudo rm -r /opt/sirb-research/secrets-research /var/lib/sirb-research` | nothing of research is left on the host | deleted with `-v` |

R5 with `-v` is permanent. Take a `pg_dump` first if the research data matters:

```bash
$C exec -T research-postgres pg_dump -U research -Fc research > research-$(date +%F).dump
```

## Automatic rollback

The guard performs R0-like pausing on its own: on production pressure, on stale telemetry, on storage, and when
it is itself missing. The manual levels are for a person's decision, or for when the guard is suspected.

## Verifying a rollback

- `docker ps --filter label=com.docker.compose.project=sirb-research` shows what is left: nothing after R2 or R5.
- `systemd-cgtop -1 --depth=1` shows no `sirb-research.slice` load after R2 or R5.
- Production's scanner cycle (`scanner_runs`), API `/healthz` and restart counts return to their pre-stage
  baseline within 30 minutes.
- After R3, production's publisher metrics key (`sirb:intel:publisher:metrics`) stops updating.
