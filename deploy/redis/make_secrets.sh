#!/usr/bin/env bash
# Creates the Redis ACL passwords as compose secrets (run once per host, as root, from the repo root):
#   bash deploy/redis/make_secrets.sh            # writes ./secrets/redis_{api,worker,intel,health}.pw if missing
#   bash deploy/redis/make_secrets.sh --rotate   # new passwords for all (then: docker compose up -d redis api worker intel-worker)
# 256 random bits each, no newline. The api / worker / intel files belong to the containers' user (uid 10001, read-only);
# redis_health is root-only (read by the Redis container's healthcheck and start script, which run as root).
# Staging has its own directory, so it never shares a password with production on the same host:
#   SECRETS_DIR=secrets-staging bash deploy/redis/make_secrets.sh    (docker-compose.staging.yml reads it)
# Never commit ./secrets or ./secrets-staging (both in .gitignore) and never copy them to another host.
set -euo pipefail
cd "$(dirname "$0")/../.."
D=${SECRETS_DIR:-secrets}
case "$D" in secrets|secrets-staging) ;; *) echo "SECRETS_DIR must be secrets or secrets-staging" >&2; exit 2;; esac
install -d -m 700 "$D"
for name in redis_api redis_worker redis_intel redis_health; do
  f="$D/$name.pw"
  if [ -s "$f" ] && [ "${1:-}" != "--rotate" ]; then echo "$f exists, kept"; continue; fi
  umask 077
  openssl rand -hex 32 | tr -d '\n' > "$f.new" && mv "$f.new" "$f"
  echo "$f written"
done
chown 10001:10001 "$D/redis_api.pw" "$D/redis_worker.pw" "$D/redis_intel.pw"
chmod 0400 "$D/redis_api.pw" "$D/redis_worker.pw" "$D/redis_intel.pw" "$D/redis_health.pw"
chown root:root "$D/redis_health.pw" 2>/dev/null || true
chmod 0711 "$D"            # traverse only (docker compose stats the files), no listing; the files themselves are 0400
