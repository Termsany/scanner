#!/usr/bin/env bash
# The research stack's own credentials (run once on the host, as root, from the repo root):
#   bash deploy/research/make_secrets.sh            # ./secrets-research/*.pw if missing, and .env.research's password
#   bash deploy/research/make_secrets.sh --rotate   # new passwords (then: docker compose -p sirb-research up -d)
# Never production's ./secrets. prod_redis_relay.pw (the hand-over, Stage D) is NOT made here: it is production's
# existing research ACL password, copied by the owner at Stage D only.
set -euo pipefail
cd "$(dirname "$0")/../.."
D=secrets-research
install -d -m 700 "$D"
for name in redis_intel redis_guard redis_relay redis_health; do
  f="$D/$name.pw"
  if [ -s "$f" ] && [ "${1:-}" != "--rotate" ]; then echo "$f exists, kept"; continue; fi
  umask 077
  openssl rand -hex 32 | tr -d '\n' > "$f.new" && mv "$f.new" "$f"
  echo "$f written"
done
chown 10001:10001 "$D/redis_intel.pw" "$D/redis_guard.pw" "$D/redis_relay.pw"
chmod 0400 "$D"/*.pw
chown root:root "$D/redis_health.pw" 2>/dev/null || true
chmod 0711 "$D"
if [ ! -s .env.research ]; then
  umask 077
  cp .env.research.example .env.research
  sed -i "s/^RESEARCH_PG_PASSWORD=.*/RESEARCH_PG_PASSWORD=$(openssl rand -hex 24)/" .env.research
  echo ".env.research written (profile off)"
fi
