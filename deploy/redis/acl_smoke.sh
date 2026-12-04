#!/usr/bin/env bash
# Redis isolation and ACL checks against a RUNNING compose project (CI compose-smoke; also usable on staging):
#   P=smoke bash deploy/redis/acl_smoke.sh
# Needs postgres, redis, api, worker, intel-worker and dashboard up. Exits non-zero at the first broken guarantee.
# Never prints a password. The last checks (fail closed) break the api's and the intel-worker's Redis passwords on
# purpose: run it on a throwaway project. FAIL_CLOSED=0 skips them (staging: P=alpha-staging FAIL_CLOSED=0).
# SECRETS_DIR: where make_secrets.sh wrote the passwords (secrets, or secrets-staging for staging).
set -euo pipefail
P=${P:-smoke}
SECRETS_DIR=${SECRETS_DIR:-secrets}
FAIL_CLOSED=${FAIL_CLOSED:-1}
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
allowed worker 'r.xadd("sirb:intel:acl-smoke", {"n": "1"}, maxlen=10)'     # the scanner's research hand-over
allowed worker 'r.set("sirb:intel:publisher:metrics:acl-smoke", "{}", ex=30)'
# the research worker (ACL user intel): consumer groups on the research bus, its heartbeat, the provider budgets
allowed intel-worker 'r.ping()'
allowed intel-worker 'r.xgroup_create("sirb:intel:acl-smoke", "acl-smoke", id="0", mkstream=True)'
allowed intel-worker 'r.xreadgroup("acl-smoke", "c1", {"sirb:intel:acl-smoke": ">"}, count=5)'
allowed intel-worker 'r.xautoclaim("sirb:intel:acl-smoke", "acl-smoke", "c2", 0)'
allowed intel-worker 'r.xack("sirb:intel:acl-smoke", "acl-smoke", "0-1")'
allowed intel-worker 'r.xpending("sirb:intel:acl-smoke", "acl-smoke")'
allowed intel-worker 'r.set("sirb:intel:worker:hb:acl-smoke", "{}", ex=30)'
allowed intel-worker 'r.get("sirb:intel:publisher:metrics:acl-smoke")'
allowed intel-worker 'r.incr("intel:budget:solana_rpc:acl-smoke")'
allowed intel-worker 'r.incr("gecko:calls:acl-smoke")'
allowed intel-worker 'r.delete("sirb:intel:acl-smoke")'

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
# the research worker gets nothing outside research: no security cache, sign-in counters, signals, live prices,
# charts / AI caches or the API's GeckoTerminal share; no pub/sub, no key listing, no dangerous / admin commands
denied intel-worker 'r.get("sec:v2:solana:acl-smoke")'
denied intel-worker 'r.set("sec:v2:solana:forged", "{}")'
denied intel-worker 'r.get("rl:acl-smoke")'
denied intel-worker 'r.incr("rl:forged")'
denied intel-worker 'r.set("sig:solana:forged", "1")'
denied intel-worker 'r.get("livepx:acl-smoke")'
denied intel-worker 'r.get("chart:v1:acl-smoke")'
denied intel-worker 'r.incr("gecko:api:acl-smoke")'
denied intel-worker 'r.publish("alpha:signals", "{}")'
denied intel-worker 'r.pubsub_channels()'
denied intel-worker 'r.scan(0)'
denied intel-worker 'r.keys("*")'
denied intel-worker 'r.flushall()'
denied intel-worker 'r.config_get("*")'
denied intel-worker 'r.acl_list()'
# and research data is not the api's: it can neither read nor forge the research bus
denied api    'r.xadd("sirb:intel:forged", {"n": "1"})'
denied api    'r.get("sirb:intel:publisher:metrics")'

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
n=$($DC logs api worker intel-worker 2>&1 | grep -c "NOPERM" || true)
[ "$n" = 0 ] && pass "no NOPERM in the api / worker / intel-worker logs" || { $DC logs api worker intel-worker 2>&1 | grep NOPERM | head -5; fail "$n NOPERM lines"; }

if [ "$FAIL_CLOSED" != 1 ]; then echo "all Redis isolation / ACL checks passed (fail-closed checks skipped)"; exit 0; fi

# (6 and 7 read the result line, not the last line: the limiter's error log can land after it in the pipe)
# 6. fail closed: with a wrong password the sign-in limiter answers 503 instead of running without limits
sudo sh -c "printf wrong-password > $SECRETS_DIR/redis_api.pw"
$DC up -d --no-deps --force-recreate api >/dev/null 2>&1
sleep 8
res=$($DC exec -T api python - <<'PY' 2>&1 | awk '/^(REFUSED|ALLOWED|DENIED)/{r=$0} {l=$0} END{print (r != "" ? r : l)}'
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

# 7. fail closed, research: with a wrong password the research worker is refused; with no usable password file it
#    refuses to start (exit 78) instead of connecting as nobody
res=$($DC exec -T intel-worker python - <<'PY' 2>&1 | awk '/^(REFUSED|ALLOWED|DENIED)/{r=$0} {l=$0} END{print (r != "" ? r : l)}'
import asyncio, os, tempfile
import redis.asyncio as aioredis
from app.config import redis_dsn

async def main():
    f = tempfile.NamedTemporaryFile("w", delete=False, dir="/tmp")
    f.write("wrong-password"); f.close()
    r = aioredis.from_url(redis_dsn(os.environ["REDIS_URL"], "intel", f.name))
    try:
        await r.xlen("sirb:intel:capture")
        print("ALLOWED")
    except Exception as e:
        print("DENIED", type(e).__name__)
    finally:
        os.unlink(f.name)

asyncio.run(main())
PY
)
case "$res" in DENIED*) pass "intel user with a wrong password refused ($res)";; *) fail "wrong intel password: $res";; esac
sudo sh -c ": > $SECRETS_DIR/redis_intel.pw"
# one foreground run (a restarting service container reports ExitCode 0 between attempts, so it is not read)
$DC stop intel-worker >/dev/null 2>&1 || true
set +e
log=$($DC run --rm --no-deps -T intel-worker 2>&1)
code=$?
set -e
if [ "$code" = 78 ] && echo "$log" | grep -q "refuses to start: Redis password file is empty"; then
  pass "empty intel password file: the research worker refuses to start (exit 78)"
else
  echo "$log" | tail -20; fail "empty intel password file: exit $code"
fi
echo "all Redis isolation / ACL checks passed"
