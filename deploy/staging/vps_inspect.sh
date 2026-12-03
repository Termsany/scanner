#!/usr/bin/env bash
# READ-ONLY inspection of the production VPS before staging (Phase 10). Run only after the owner authorises it.
#
#   bash deploy/staging/vps_inspect.sh > /tmp/vps_inspect.txt      # as the normal deploy user, no sudo needed
#
# It changes nothing: no restart, no write outside stdout, no package install, no config edit, and no database
# connection (production PostgreSQL / Redis are NOT queried: that needs its own approval, see the runbook).
# It never prints environment variables, .env files, container environments or keys. Anything that still looks
# like a secret (long base58 / hex / base64 runs, KEY= / TOKEN= / PASSWORD= values) is masked on the way out.
set -u
APP_DIR="${APP_DIR:-/opt/alpha-scanner}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/alpha-scanner}"
PROJECT="${PROJECT:-alpha-scanner}"

redact() {
  sed -E \
    -e 's/((KEY|TOKEN|SECRET|PASSWORD|PASS|MNEMONIC|SEED)[A-Z_]*[=:][[:space:]]*)[^[:space:]]+/\1<redacted>/Ig' \
    -e 's/[1-9A-HJ-NP-Za-km-z]{43,}/<b58>/g' \
    -e 's/[A-Fa-f0-9]{40,}/<hex>/g' \
    -e 's#[A-Za-z0-9+/]{60,}={0,2}#<b64>#g' \
    -e 's#(postgres(ql)?(\+asyncpg)?://[^:/@]+:)[^@]+@#\1<redacted>@#g' \
    -e 's#(redis://[^:/@]*:)[^@]+@#\1<redacted>@#g'
}

section() { printf '\n===== %s =====\n' "$1"; }
run() { printf '$ %s\n' "$*"; timeout 20 "$@" 2>&1 | head -n "${LINES_MAX:-80}"; }

{
section "host"
run date -u
run uname -srm
run uptime
run nproc
run sh -c "lscpu | grep -E 'Model name|^CPU\(s\)|Thread|MHz|Hypervisor|Virtualization'"
run free -m
run df -h -x tmpfs -x devtmpfs -x overlay
run df -i /
for p in cpu memory io; do [ -r /proc/pressure/$p ] && run cat /proc/pressure/$p; done
run cat /proc/loadavg

section "docker (no environments, no logs content)"
run docker version --format 'server {{.Server.Version}} client {{.Client.Version}}'
run docker compose version
run docker compose ls
run docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}'
run docker stats --no-stream --format 'table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.NetIO}}\t{{.BlockIO}}\t{{.PIDs}}'
for c in $(docker ps --format '{{.Names}}' 2>/dev/null); do
  run docker inspect --format '{{.Name}} cpus={{.HostConfig.NanoCpus}} mem={{.HostConfig.Memory}} restart={{.HostConfig.RestartPolicy.Name}} health={{with index .State "Health"}}{{index . "Status"}}{{else}}none{{end}} started={{.State.StartedAt}} restarts={{.RestartCount}} ro={{.HostConfig.ReadonlyRootfs}}' "$c"
  # error counts only (log lines can carry user data): never the lines themselves
  printf '%s errors/1h: ' "$c"; timeout 20 docker logs --since 1h "$c" 2>&1 | grep -ciE 'error|traceback|exception'
done
run docker system df
run docker volume ls
run docker network ls
run docker image ls --format 'table {{.Repository}}\t{{.Tag}}\t{{.CreatedSince}}\t{{.Size}}'

section "network (listening sockets, firewall)"
run ss -tln
run ss -s
if sudo -n true 2>/dev/null; then run sudo -n ufw status verbose; else echo "ufw: needs sudo, skipped"; fi
run sh -c "ls /etc/nginx/sites-enabled/ 2>/dev/null"
run sh -c "grep -hE '^\s*(server_name|listen|proxy_pass|limit_req|client_max_body_size)' /etc/nginx/sites-enabled/* 2>/dev/null"

section "services and schedules"
run systemctl list-units --type=service --state=running --no-pager --no-legend
run systemctl list-timers --no-pager --no-legend
run crontab -l

section "application checkout (no .env contents)"
run git -C "$APP_DIR" rev-parse HEAD
run git -C "$APP_DIR" rev-parse --abbrev-ref HEAD
run git -C "$APP_DIR" log --oneline -5
run git --no-optional-locks -C "$APP_DIR" status --short   # no index refresh: nothing is written
run sh -c "ls -la '$APP_DIR' '$APP_DIR/backend' | grep -E '\.env|docker-compose'"
run sh -c "stat -c '%n %a %U' '$APP_DIR/backend/.env' '$APP_DIR/.env' 2>/dev/null"   # permissions only

section "backups (listing only)"
run sh -c "ls -lht '$BACKUP_DIR' | head -15"
run sh -c "du -sh '$BACKUP_DIR'"

section "capacity for a staging copy"
run sh -c "docker system df -v 2>/dev/null | sed -n '/VOLUME NAME/,/^$/p'"
run sh -c "ls /var/lib/docker 2>/dev/null >/dev/null && echo docker-root-readable || echo docker-root-not-readable"
} 2>&1 | redact
