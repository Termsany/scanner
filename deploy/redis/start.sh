#!/bin/sh
# Redis with one ACL user per client (docs/security/REDIS_ACL.md). Runs as root only long enough to read the compose
# secrets, hands redis-server nothing but SHA-256 hashes of the passwords, then the image's entrypoint drops to the
# unprivileged `redis` user. No plaintext password reaches the command line, the environment or a file Redis can read.
set -eu

pwhash() {   # SHA-256 of a secret file's content, whitespace and newlines removed (the clients strip it the same way)
  f="/run/secrets/$1"
  [ -s "$f" ] || { echo "redis start: secret $1 missing or empty" >&2; exit 1; }
  tr -d ' \t\r\n' < "$f" | sha256sum | cut -d' ' -f1
}

API=$(pwhash redis_api)
WORKER=$(pwhash redis_worker)
HEALTH=$(pwhash redis_health)

# Commands: connection, read, write, transactions, pub/sub; never the dangerous or admin ones (FLUSHALL, KEYS,
# CONFIG, DEBUG, SHUTDOWN, CLIENT KILL, ...). Keys and channels: only the prefixes each client really uses. The api
# only listens on alpha:signals (WebSocket fan-out); only the worker may announce a signal.
CMDS="-@all +@connection +@read +@write +@transaction +@pubsub -@dangerous -@admin"

exec docker-entrypoint.sh redis-server \
  --save "" --appendonly no --protected-mode yes \
  --user default off resetpass resetkeys resetchannels -@all \
  --user health on "#$HEALTH" resetkeys resetchannels -@all +ping \
  --user api on "#$API" resetkeys resetchannels $CMDS -publish -spublish \
      "~rl:*" "~chart:*" "~ai:*" "~gecko:*" "%R~livepx:*" "&alpha:signals" \
  --user worker on "#$WORKER" resetkeys resetchannels $CMDS \
      "~sec:*" "~sig:*" "~gecko:*" "~livepx:*" "&alpha:signals"
