#!/bin/sh
# The research stack's OWN Redis (docker-compose.research.yml): ACL users built from ./secrets-research, never
# production's ./secrets. Same pattern as deploy/redis/start.sh: redis-server only gets SHA-256 hashes, then the
# image's entrypoint drops to the unprivileged `redis` user. No persistence; memory bounded with noeviction, so a full
# Redis refuses writes (the relay then stops acknowledging production entries: backpressure, counted, never evicted).
set -eu

pwhash() {
  f="/run/secrets/$1"
  [ -s "$f" ] || { echo "research redis start: secret $1 missing or empty" >&2; exit 1; }
  tr -d ' \t\r\n' < "$f" | sha256sum | cut -d' ' -f1
}

INTEL=$(pwhash redis_intel)
GUARD=$(pwhash redis_guard)
RELAY=$(pwhash redis_relay)
HEALTH=$(pwhash redis_health)

BASE="-@all +@connection +@read +@write +@stream +@transaction -@pubsub -@dangerous -@admin -scan -randomkey -keys"

exec docker-entrypoint.sh redis-server \
  --save "" --appendonly no --protected-mode yes \
  --maxmemory 64mb --maxmemory-policy noeviction \
  --user default off resetpass resetkeys resetchannels -@all \
  --user health on "#$HEALTH" resetkeys resetchannels -@all +ping \
  --user intel on "#$INTEL" resetkeys resetchannels $BASE "~sirb:intel:*" "~intel:budget:*" "~gecko:*" \
  --user guard on "#$GUARD" resetkeys resetchannels $BASE "~sirb:intel:*" \
  --user relay on "#$RELAY" resetkeys resetchannels $BASE "~sirb:intel:capture" "~sirb:intel:tap" "~sirb:intel:trades" \
      "~sirb:intel:publisher:metrics" "~sirb:intel:relay:status"
