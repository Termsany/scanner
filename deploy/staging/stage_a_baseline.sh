#!/usr/bin/env bash
# Stage A baseline on the STAGING project only (every research flag off). Read-only against staging; never touches
# the production project. Default: 15 min warm-up (not counted), then 60 min of samples.
#
#   bash deploy/staging/stage_a_baseline.sh [minutes=60] [warmup=15] > stage_a_$(date -u +%Y%m%dT%H%MZ).txt
set -euo pipefail
MIN="${1:-60}"; WARM="${2:-15}"
P="alpha-staging"
DC="docker compose -p $P -f docker-compose.yml -f docker-compose.staging.yml --env-file .env.staging"

[ "$($DC config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])')" = "$P" ] \
  || { echo "not the staging project; stop"; exit 1; }
$DC config > /tmp/staged.yml && python3 deploy/staging/stage_a_preflight.py /tmp/staged.yml --stage A

echo "warm-up ${WARM} min, then ${MIN} min of samples; start $(date -u +%FT%TZ); commit $(git rev-parse --short HEAD)"
sleep $((WARM * 60))
T0=$(date -u +%FT%TZ)
for i in $(seq 1 "$MIN"); do
  docker stats --no-stream --format '{{.Name}},{{.CPUPerc}},{{.MemUsage}},{{.BlockIO}}' \
    | grep "^$P-" | sed "s/^/$(date -u +%TZ),/"
  cat /proc/loadavg | sed "s/^/$(date -u +%TZ),loadavg,/"
  [ -r /proc/pressure/cpu ] && head -1 /proc/pressure/cpu | sed "s/^/$(date -u +%TZ),psi_cpu,/"
  sleep 60
done
T1=$(date -u +%FT%TZ)

echo "== scanner cycle times on the STAGING database, $T0 .. $T1 =="
$DC exec -T postgres psql -U alpha -d alpha -v ON_ERROR_STOP=1 -At -F ' ' -c "
  SELECT count(*) AS cycles,
         round(percentile_cont(0.50) WITHIN GROUP (ORDER BY extract(epoch FROM finished_at - started_at))::numeric, 2) AS p50_s,
         round(percentile_cont(0.95) WITHIN GROUP (ORDER BY extract(epoch FROM finished_at - started_at))::numeric, 2) AS p95_s,
         round(percentile_cont(0.99) WITHIN GROUP (ORDER BY extract(epoch FROM finished_at - started_at))::numeric, 2) AS p99_s,
         sum(CASE WHEN ok THEN 0 ELSE 1 END) AS failed
  FROM scanner_runs WHERE started_at >= '$T0' AND started_at < '$T1' AND finished_at IS NOT NULL;"
echo "== restarts / health =="
for c in $(docker ps --filter "label=com.docker.compose.project=$P" --format '{{.Names}}'); do
  docker inspect --format '{{.Name}} restarts={{.RestartCount}} health={{with index .State "Health"}}{{index . "Status"}}{{else}}none{{end}}' "$c"
done
echo "done $(date -u +%FT%TZ)"
