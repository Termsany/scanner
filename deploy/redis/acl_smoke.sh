#!/usr/bin/env bash
# Redis isolation and ACL checks against a RUNNING compose project (CI compose-smoke; also usable on staging):
#   P=smoke bash deploy/redis/acl_smoke.sh
# Needs postgres, redis, api, worker and dashboard up. Exits non-zero at the first broken guarantee. Never prints a
# password. The last check (fail closed) breaks the api's Redis password on purpose: run it on a throwaway project.
set -euo pipefail
P=${P:-smoke}
DC="docker compose -p $P"
pass() { echo "PASS  $*"; }
fail() { echo "FAIL  $*"; exit 1; }

# probe <service> <expression on `r`>: runs it with that service's own Redis credentials (REDIS_USERNAME and the
# secret file, through app.config.redis_dsn) and prints "ALLOWED <result>" or "DENIED <error type>"
probe() {
  $DC exec -T "$1" python - "$2" <<'PY' 2>&1 | tail -1
import asyncio, sys
import redis.asyncio as aioredis
from app.config import get_settings

async def main():
    r = aioredis.from_url(get_settings().redis_dsn(), decode_responses=True)
    try:
        res = await eval(sys.argv[1], {"r": r})
        print("ALLOWED", repr(res)[:40])
    except Exception as e:
        print("DENIED", type(e).__name__)

asyncio.run(main())
PY
}
allowed() { res=$(probe "$1" "$2"); case "$res" in ALLOWED*) pass "$1 may: $2 ($res)";; *) fail "$1 cannot: $2 ($res)";; esac; }
denied()  { res=$(probe "$1" "$2"); case "$res" in DENIED*)  pass "$1 refused: $2 ($res)";; *) fail "$1 allowed: $2 ($res)";; esac; }

# 1. no anonymous access: the default user is off
out=$(docker run --rm --network "${P}_data" redis:7-alpine redis-cli -h redis ping 2>&1 || true)
echo "$out" | grep -qE "NOAUTH|WRONGPASS|NOPERM" && pass "anonymous client refused ($out)" || fail "anonymous client got: $out"

# 2. each client signs in as its own user and can do its own job
allowed api    'r.ping()'
allowed api    'r.set("rl:acl-smoke", "1", ex=30)'
allowed api    'r.get("livepx:acl-smoke")'
allowed api    'r.set("chart:v1:acl-smoke", "{}", ex=30)'
allowed api    'r.incr("gecko:api:acl-smoke")'
allowed worker 'r.ping()'
allowed worker 'r.set("sec:v2:solana:acl-smoke", "{}", ex=30)'
allowed worker 'r.set("sig:solana:acl-smoke", "1", ex=30, nx=True)'
allowed worker 'r.set("livepx:acl-smoke", "{}", ex=30)'
allowed worker 'r.publish("alpha:signals", "{}")'

# 3. least privilege: the api can neither forge nor read the security cache, nor forge live prices; nobody may run
#    dangerous or admin commands; the worker cannot touch the sign-in limiter's counters
denied api    'r.set("sec:v2:solana:forged", "{}")'
denied api    'r.get("sec:v2:solana:acl-smoke")'
denied api    'r.set("livepx:forged", "1")'
denied api    'r.publish("alpha:signals", "{}")'                # only the worker announces signals
denied api    'r.flushall()'
denied api    'r.keys("*")'
denied api    'r.config_get("*")'
denied worker 'r.set("rl:forged", "0")'
denied worker 'r.flushall()'
denied worker 'r.set("other:key", "1")'

# 4. network isolation: the dashboard cannot reach Redis or PostgreSQL; Redis has no route to the internet
for target in redis:6379 postgres:5432; do
  res=$($DC exec -T dashboard node -e "
    const [h,p]=process.argv[1].split(':');
    const s=require('net').connect(+p,h);
    s.setTimeout(4000,()=>{console.log('blocked timeout');process.exit(0)});
    s.on('error',e=>{console.log('blocked',e.code);process.exit(0)});
    s.on('connect',()=>{console.log('REACHED');process.exit(0)});" "$target" 2>&1 | tail -1)
  case "$res" in blocked*) pass "dashboard cannot reach $target ($res)";; *) fail "dashboard reached $target ($res)";; esac
done
if $DC exec -T redis wget -q -T 5 -O /dev/null http://1.1.1.1/ 2>/dev/null; then fail "redis reached the internet"; fi
pass "redis has no route to the internet"

# 5. nothing logged a permission error during the run (a missing ACL rule would show up here)
n=$($DC logs api worker 2>&1 | grep -c "NOPERM" || true)
[ "$n" = 0 ] && pass "no NOPERM in the api / worker logs" || { $DC logs api worker 2>&1 | grep NOPERM | head -5; fail "$n NOPERM lines"; }

# 6. fail closed: with a wrong password the sign-in limiter answers 503 instead of running without limits
sudo sh -c 'printf wrong-password > secrets/redis_api.pw'
$DC up -d --no-deps --force-recreate api >/dev/null 2>&1
sleep 8
# read the result line, not the pipe's last line: the limiter's error log can land after it
res=$($DC exec -T api python - <<'PY' 2>&1 | awk '/^(REFUSED|ALLOWED)/{r=$0} {l=$0} END{print (r != "" ? r : l)}'
import asyncio
from fastapi import HTTPException
from app import users

async def main():
    try:
        await users.too_many("acl-smoke")
        print("ALLOWED (limiter ran without Redis)")
    except HTTPException as e:
        print("REFUSED", e.status_code)

asyncio.run(main())
PY
)
[ "$res" = "REFUSED 503" ] && pass "wrong Redis password: the sign-in limiter fails closed (503)" || fail "wrong password: $res"
echo "all Redis isolation / ACL checks passed"
