#!/usr/bin/env bash
# Creates the Redis ACL passwords as compose secrets (run once per host, as root, from the repo root):
#   bash deploy/redis/make_secrets.sh            # writes ./secrets/redis_{api,worker,intel,health}.pw if missing
#   bash deploy/redis/make_secrets.sh --rotate   # new passwords for all (then: docker compose up -d redis api worker intel-worker)
# 256 random bits each, no newline. The api / worker / intel files belong to the containers' user (uid 10001, read-only);
# redis_health is root-only (read by the Redis container's healthcheck and start script, which run as root).
# Never commit ./secrets (it is in .gitignore) and never copy it to another host.
set -euo pipefail
cd "$(dirname "$0")/../.."
install -d -m 700 secrets
for name in redis_api redis_worker redis_intel redis_health; do
  f="secrets/$name.pw"
  if [ -s "$f" ] && [ "${1:-}" != "--rotate" ]; then echo "$f exists, kept"; continue; fi
  umask 077
  openssl rand -hex 32 | tr -d '\n' > "$f.new" && mv "$f.new" "$f"
  echo "$f written"
done
chown 10001:10001 secrets/redis_api.pw secrets/redis_worker.pw secrets/redis_intel.pw
chmod 0400 secrets/redis_api.pw secrets/redis_worker.pw secrets/redis_intel.pw secrets/redis_health.pw
chown root:root secrets/redis_health.pw 2>/dev/null || true
chmod 0711 secrets            # traverse only (docker compose stats the files), no listing; the files themselves are 0400
