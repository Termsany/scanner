#!/usr/bin/env bash
# The research bus end to end, on a RUNNING compose project with the Redis ACLs on (CI compose-smoke; usable on
# staging too):   P=smoke bash deploy/redis/intel_bus_smoke.sh
# Needs redis, worker and intel-worker up. Each side uses only its own credentials:
#   the scanner (`worker` container, ACL user worker) publishes to a test stream and writes its publisher metrics;
#   the research worker (`intel-worker` container, ACL user intel, settings built by app.intel.worker_env, so the
#   secret-isolation check runs too) consumes with a consumer group, "crashes" with messages in flight, has them
#   claimed by another consumer, acknowledges, then reads the metrics and its own live heartbeat.
# Uses its own stream (sirb:intel:smoke), never the real capture / tap streams. Never prints a password.
set -euo pipefail
P=${P:-smoke}
DC="docker compose -p $P"
pass() { echo "PASS  $*"; }
fail() { echo "FAIL  $*"; exit 1; }

# 1. the research worker is running, healthy by its own check, and was not refused at start-up
state=$(docker inspect -f '{{.State.Running}} {{.RestartCount}}' "${P}-intel-worker-1")
[ "$state" = "true 0" ] && pass "intel-worker running, no restarts" || { $DC logs --tail 40 intel-worker; fail "intel-worker: $state"; }
$DC exec -T intel-worker python -m app.intel.worker --health && pass "intel-worker heartbeat fresh (--health)" \
  || fail "intel-worker --health"
if $DC logs intel-worker 2>&1 | grep -qE "refuses to start|NOPERM|WRONGPASS|NOAUTH"; then
  $DC logs intel-worker 2>&1 | grep -E "refuses to start|NOPERM|WRONGPASS|NOAUTH" | head -5
  fail "intel-worker logged a refusal or a Redis permission error"
fi
pass "no refusal or Redis permission error in the intel-worker log"

# 2. the scanner publishes (its own ACL user) and reports its publisher metrics
out=$($DC exec -T worker python - <<'PY' 2>&1 | tail -1
import asyncio
from app.config import get_settings
from app.intel.bus import Publisher, bus_from_settings

S = "sirb:intel:smoke"

async def main():
    s = get_settings()
    bus = bus_from_settings(s)
    await bus.delete(S)
    for i in range(5):
        await bus.add(S, {b"n": str(i).encode()})
    ok = await Publisher(bus, s).report_once()
    print("PRODUCED", await bus.xlen(S), ok)
    await bus.close()

asyncio.run(main())
PY
)
[ "$out" = "PRODUCED 5 True" ] && pass "scanner published 5 messages and its metrics ($out)" || fail "producer: $out"

# 3. the research worker consumes, survives a consumer crash, acknowledges; reads metrics and its heartbeat
out=$($DC exec -T intel-worker python - <<'PY' 2>&1 | tail -1
import asyncio, json, socket
from app.intel.bus import bus_from_settings
from app.intel.worker_env import worker_settings

S, G = "sirb:intel:smoke", "smoke"

async def main():
    s = worker_settings()                       # refuses trading secrets, exactly like the worker
    bus = bus_from_settings(s)
    try:
        await bus.ensure_group(S, G)
        first = await bus.read_new(S, G, "crashed", 3)
        assert len(first) == 3, f"consume: {len(first)}"
        # "crashed" dies without acknowledging: another consumer takes its messages over
        taken = await bus.claim(S, G, "survivor", 0, 10)
        assert [m for m, _ in taken] == [m for m, _ in first], "claim did not recover the in-flight messages"
        times = await bus.deliveries(S, G, [m for m, _ in taken])
        assert all(n >= 2 for n in times.values()), f"delivery counts {times}"
        await bus.ack(S, G, [m for m, _ in taken])
        rest = await bus.read_new(S, G, "survivor", 10)
        assert len(rest) == 2, f"rest: {len(rest)}"
        await bus.ack(S, G, [m for m, _ in rest])
        assert await bus.pending_count(S, G) == 0, "messages still pending"
        assert await bus.xlen(S) == 0, "acknowledged messages left in the stream"
        m = json.loads(await bus.get("sirb:intel:publisher:metrics") or b"null")
        assert isinstance(m, dict) and "handover_us" in m, f"publisher metrics: {m!r}"[:120]
        hb = await bus.get(f"sirb:intel:worker:hb:{socket.gethostname()}-1")
        assert hb and json.loads(hb).get("consumer"), "no live heartbeat from the research worker"
        print("CONSUMED 5 recovered 3 acked 5 metrics ok heartbeat ok")
    finally:
        await bus.delete(S)
        await bus.close()

asyncio.run(main())
PY
)
case "$out" in CONSUMED*) pass "research worker: $out";; *) fail "consumer: $out";; esac
echo "all research bus checks passed"
