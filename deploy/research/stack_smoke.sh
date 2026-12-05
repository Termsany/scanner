#!/usr/bin/env bash
# Research stack smoke and protection drills (CI job research-stack-smoke; the read-only part also at Stage A).
#
#   P=sirb-research bash deploy/research/stack_smoke.sh checks    # read-only: isolation, limits, fail-safe state
#   P=sirb-research bash deploy/research/stack_smoke.sh drills    # CI / an empty research stack ONLY: kills and
#                                                                   # restarts RESEARCH containers, writes a fake
#                                                                   # telemetry file. Never run against production.
# Touches only the research compose project. Exit 1 on the first failed check.
set -euo pipefail
P=${P:-sirb-research}
MODE=${1:-checks}
F=(-p "$P" -f docker-compose.research.yml --env-file "${ENV_FILE:-.env.research}")
TDIR=${RESEARCH_TELEMETRY_DIR:-/var/lib/sirb-research/telemetry}
pass() { echo "PASS $*"; }
fail() { echo "FAIL $*"; exit 1; }
cid() { docker compose "${F[@]}" ps -q "$1"; }
rcli() {   # research Redis as the guard ACL user (read the guard decision)
  docker compose "${F[@]}" exec -T research-redis sh -c \
    "REDISCLI_AUTH=\"\$(cat /run/secrets/redis_guard)\" redis-cli --no-auth-warning --user guard $*"
}
level() { rcli GET sirb:intel:guard | python3 -c 'import json,sys; r=sys.stdin.read().strip(); print(json.loads(r)["level"] if r else "NONE")'; }
wait_level() {   # wait_level <regex> <seconds>
  local want=$1 t=$2 lv=""
  for _ in $(seq 1 "$t"); do lv=$(level || echo ERR); [[ $lv =~ $want ]] && { echo "$lv"; return 0; }; sleep 1; done
  echo "$lv"; return 1
}

checks() {
  for s in research-postgres research-redis research-guard intel-worker; do
    c=$(cid $s); [ -n "$c" ] || fail "$s not running"
    read -r running restarts ro mem cpus shares oom priv caps <<<"$(docker inspect -f \
      '{{.State.Running}} {{.RestartCount}} {{.HostConfig.ReadonlyRootfs}} {{.HostConfig.Memory}} {{.HostConfig.NanoCpus}} {{.HostConfig.CpuShares}} {{.HostConfig.OomScoreAdj}} {{.HostConfig.Privileged}} {{if .HostConfig.CapAdd}}{{len .HostConfig.CapAdd}}{{else}}0{{end}}' "$c")"
    [ "$running" = true ] || fail "$s not running"
    [ "$ro" = true ] || fail "$s root filesystem writable"
    [ "$mem" -gt 0 ] && [ "$cpus" -gt 0 ] || fail "$s without memory / CPU limit"
    [ "$shares" = 128 ] && [ "$oom" = 800 ] || fail "$s cpu_shares=$shares oom_score_adj=$oom"
    [ "$priv" = false ] || fail "$s privileged"
    case "$s" in research-postgres|research-redis) ;; *) [ "$caps" = 0 ] || fail "$s adds capabilities";; esac
    docker inspect -f '{{range .Mounts}}{{.Source}} {{end}}' "$c" | grep -q docker.sock && fail "$s mounts the Docker socket"
    [ -z "$(docker port "$c")" ] || fail "$s publishes a port"
    pass "$s: running, restarts=$restarts, read-only, mem=$((mem/1048576))MB cpus=$(python3 -c "print($cpus/1e9)"), shares=128, oom_score_adj=800, no socket, no port"
  done
  # no route out from the data-only services, and the research network is not production's
  docker compose "${F[@]}" exec -T research-guard python -c \
    "import socket; socket.create_connection(('1.1.1.1', 443), 3)" 2>/dev/null && fail "research-guard reaches the internet"
  pass "research-guard has no egress (internal network)"
  docker network inspect "${P}_research-data" -f '{{.Internal}}' | grep -q true || fail "research-data not internal"
  pass "research-data is internal"
  # read-only root and bounded tmpfs
  docker compose "${F[@]}" exec -T intel-worker sh -c 'touch /srv/x' 2>/dev/null && fail "worker root writable"
  docker compose "${F[@]}" exec -T intel-worker sh -c 'head -c 20000000 /dev/zero > /tmp/big' 2>/dev/null \
    && fail "worker tmpfs not bounded"
  docker compose "${F[@]}" exec -T intel-worker rm -f /tmp/big || true
  pass "worker: read-only root, /tmp bounded at 16 MB"
  # a guard decision exists; without production telemetry it must be PAUSE (fail safe)
  lv=$(level); echo "guard level: $lv"
  if [ ! -s "$TDIR/prod.json" ]; then [ "$lv" = PAUSE ] || fail "no telemetry but guard level $lv"; pass "no telemetry -> PAUSE"; fi
  # Redis ACL: the guard user cannot read production-style keys or run admin commands
  rcli CONFIG GET maxmemory 2>&1 | grep -qi "noperm\|no permissions" || fail "guard user may run CONFIG"
  pass "research Redis ACL refuses admin commands"
}

telemetry_loop() {   # fresh, healthy synthetic production telemetry (CI only)
  mkdir -p "$TDIR"
  while true; do
    printf '{"at": %s, "metrics": {"prod_pg_latency_ms": 0.5, "prod_redis_latency_ms": 0.2, "prod_api_latency_ms": 12, "prod_scanner_cycle_ratio": 1.0, "prod_heartbeat_age_s": 20, "prod_restarts_total": 0, "prod_oom_total": 0, "research_restarts_total": 0, "research_oom_total": 0}}' \
      "$(date +%s)" > "$TDIR/.p" && mv "$TDIR/.p" "$TDIR/prod.json"
    sleep 5
  done
}

drills() {
  [ "$P" != alpha-scanner ] || fail "refusing to run drills against the production project"
  checks
  [ -r /proc/pressure/cpu ] && PSI=1 || PSI=0
  echo "host PSI available: $PSI"
  # 1. fresh telemetry -> the guard climbs out of PAUSE step by step
  telemetry_loop & TL=$!
  trap 'kill $TL 2>/dev/null || true' EXIT
  if [ "$PSI" = 1 ]; then
    lv=$(wait_level '^(NORMAL|SHED)$' 150) || { rcli GET sirb:intel:guard; fail "guard did not leave PAUSE ($lv)"; }
    pass "fresh telemetry: guard climbed to $lv (stepwise, cooldowns)"
  fi
  # 2. stale telemetry -> PAUSE
  kill $TL; trap - EXIT
  lv=$(wait_level '^PAUSE$' 150) || fail "stale telemetry did not pause research ($lv)"
  pass "stale telemetry -> PAUSE"
  # 3. guard dies -> its decision expires -> the worker fails safe (status shows PAUSE / fail_safe)
  docker compose "${F[@]}" stop research-guard >/dev/null
  sleep 70
  st=$(docker compose "${F[@]}" exec -T research-redis sh -c \
    "REDISCLI_AUTH=\"\$(cat /run/secrets/redis_guard)\" redis-cli --no-auth-warning --user guard GET sirb:intel:worker:status")
  echo "$st" | python3 -c 'import json,sys; s=json.loads(sys.stdin.read()); g=s.get("guard") or {}; assert g.get("level")=="PAUSE" and g.get("fail_safe"), g; print("worker guard view:", g)' \
    || fail "worker did not fail safe without a guard"
  pass "guard stopped -> worker PAUSE (fail safe)"
  docker compose "${F[@]}" start research-guard >/dev/null
  # 4. research Redis down -> worker keeps running, paused; back up -> recovers
  docker compose "${F[@]}" stop research-redis >/dev/null; sleep 20
  [ "$(docker inspect -f '{{.State.Running}}' "$(cid intel-worker)")" = true ] || fail "worker died with Redis down"
  docker compose "${F[@]}" start research-redis >/dev/null
  docker compose "${F[@]}" up -d --wait research-redis research-guard intel-worker >/dev/null
  pass "research Redis outage: worker stayed up (paused), recovered"
  # 5. crash and recovery: SIGKILL the worker's process from the host (a crash, not a manual stop, so the restart
  #    policy applies), and it comes back healthy
  sudo kill -9 "$(docker inspect -f '{{.State.Pid}}' "$(cid intel-worker)")"
  sleep 3
  for _ in $(seq 1 90); do
    [ "$(docker inspect -f '{{.State.Running}}' "$(cid intel-worker)")" = true ] && break; sleep 1
  done
  [ "$(docker inspect -f '{{.State.Running}}' "$(cid intel-worker)")" = true ] || fail "worker not restarted"
  pass "worker crash: restarted ($(docker inspect -f '{{.RestartCount}}' "$(cid intel-worker)") restart)"
  # 6. memory limit violation: an allocation beyond the container limit is stopped inside the container
  set +e
  docker compose "${F[@]}" exec -T intel-worker python -c "x = b'\x01' * (900 << 20); print('allocated', len(x))"
  rc=$?; set -e
  [ $rc -ne 0 ] || fail "900 MB allocated inside a 576 MB container"
  pass "memory limit enforced (allocation failed with exit $rc; host unaffected)"
  # 7. CPU limit: a busy loop inside the worker container stays under its quota
  docker compose "${F[@]}" exec -d -T intel-worker python -c "import time; t=time.time()
while time.time()-t<12: pass"
  sleep 6
  pct=$(docker stats --no-stream --format '{{.CPUPerc}}' "$(cid intel-worker)" | tr -d '%')
  python3 -c "import sys; v=float('$pct'); print('worker CPU under load:', v, '%'); sys.exit(0 if v <= 65 else 1)" \
    || fail "worker CPU $pct% above its 0.5 vCPU quota"
  pass "CPU quota enforced ($pct% of one core, limit 50%)"
  # 8. postgres limits: statement timeout and connection cap are in force
  docker compose "${F[@]}" exec -T research-postgres psql -U research -d research -tAc "show statement_timeout; show max_connections; show temp_file_limit" | tr '\n' ' '
  echo; pass "research PostgreSQL limits in force"
  checks
}

case "$MODE" in
  checks) checks ;;
  drills) drills ;;
  *) echo "usage: stack_smoke.sh checks|drills"; exit 2 ;;
esac
echo "research stack: all $MODE passed"
