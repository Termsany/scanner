"""Single-VPS research stack: the one-way relay (bounded, at least once, gaps carried), the research worker under
the guard (fail safe, priorities, every skip recorded, Redis failure), the compose isolation invariants
(deploy/research/research_preflight.py), the research schema init, and outcome absence confirmation
(missing data is never a negative outcome)."""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import os
import time
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.config import Settings
from tests.intel_helpers import T0, run_db

ROOT = Path(__file__).resolve().parents[2]
_P = ROOT / "deploy" / "research" / "research_preflight.py"
_spec = importlib.util.spec_from_file_location("research_preflight", _P)
pf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pf)


def S(**kw):
    base = {"intel_capture_enabled": True, "intel_discovery_enabled": True, "intel_worker_mode": "remote",
            "intel_bus_max_backlog": 50, "intel_bus_local_queue": 8, "intel_bus_max_retries": 3,
            "intel_bus_claim_idle_ms": 0, "intel_offload": "inline", "intel_capture_every_n_cycles": 1,
            "intel_guard_required": True, "intel_research_profile": "minimal",
            "intel_worker_health_file": os.path.join(os.environ.get("TEMP", "/tmp"), f"hb-{os.getpid()}.json")}
    base.update(kw)
    return Settings(_env_file=None).model_copy(update=base)


def msg(i, epoch="e1", body=None):
    from app.intel.bus import Message

    return Message("capture", f"k{i}", body or {}, epoch=epoch, seq=i).fields()


async def count(sf, model, *where):
    async with sf() as s:
        q = select(func.count()).select_from(model)
        for w in where:
            q = q.where(w)
        return int((await s.execute(q)).scalar() or 0)


async def publish_guard(bus, level_n, allowed, at=None):
    from app.intel.guard import LEVELS

    await bus.set("sirb:intel:guard", json.dumps({"at": at or time.time(), "level": LEVELS[level_n],
                                                  "level_n": level_n, "allowed": allowed,
                                                  "cpu_scale": 1.0, "reasons": []}).encode(), ttl_s=60)


# ---- relay ----------------------------------------------------------------------------------------------------------
def test_relay_copies_unchanged_and_acks_only_after_copy():
    from app.intel.bus import MemoryBus, decode
    from app.intel.relay import RELAY_GROUP, Relay

    async def go():
        src, dst = MemoryBus(), MemoryBus()
        for i in range(1, 6):
            await src.add("sirb:intel:capture", msg(i))
        await src.set("sirb:intel:publisher:metrics", b'{"at": 1}')
        r = Relay(src, dst, streams=("capture",))
        assert await r.pass_once() == 5
        assert await src.xlen("sirb:intel:capture") == 0                 # acknowledged (and deleted) in production
        got = [decode(f) for _, f in await dst.range("sirb:intel:capture", 10)]
        assert [m.seq for m in got] == [1, 2, 3, 4, 5] and got[0].epoch == "e1"
        assert await dst.get("sirb:intel:publisher:metrics") == b'{"at": 1}'
        assert json.loads(await dst.get("sirb:intel:relay:status"))["stats"]["capture"]["copied"] == 5
        # a copy that fails is NOT acknowledged: re-read from the relay's own pending entries next time
        await src.add("sirb:intel:capture", msg(6))
        dst.fail_next_add = 1
        assert await r.pass_once() == 0 and r.stats["capture"]["errors"] == 1
        assert await src.pending_count("sirb:intel:capture", RELAY_GROUP) == 1
        assert await r.pass_once() == 1 and await src.xlen("sirb:intel:capture") == 0
    asyncio.run(go())


def test_relay_backpressure_when_research_side_is_full():
    from app.intel.bus import MemoryBus
    from app.intel.relay import Relay

    async def go():
        src, dst = MemoryBus(), MemoryBus()
        for i in range(1, 11):
            await src.add("sirb:intel:capture", msg(i))
        r = Relay(src, dst, streams=("capture",), max_backlog={"capture": 4})
        await r.pass_once()
        assert await dst.xlen("sirb:intel:capture") == 4
        assert await src.xlen("sirb:intel:capture") == 6              # waits in production's bounded stream
        assert await r.pass_once() == 0 and r.stats["capture"]["held_full"] >= 1
    asyncio.run(go())


def test_producer_drops_behind_a_full_relay_become_recorded_gaps():
    """End to end: Publisher (production) -> relay -> research worker. The research side is full, production's
    bounded stream fills, the producer drops and counts; the worker records the loss as a gap. Nothing silent."""
    from app.intel.bus import MemoryBus, Publisher
    from app.intel.models import DataQualityEvent
    from app.intel.relay import Relay
    from tests.test_research_worker import cycle as mk_cycle

    async def body(sf):
        from app.intel.capture import RemoteCapture

        prod, research = MemoryBus(), MemoryBus()
        st = S(intel_bus_max_backlog=3)
        pub = Publisher(prod, st)
        rc = RemoteCapture(st, pub)
        relay = Relay(prod, research, streams=("capture",), max_backlog={"capture": 2})
        for i in range(8):                                   # research side holds 2, production 3, the rest drop
            rc.submit(mk_cycle(cycle_id=f"2026-11-01T12:{i:02d}:00+00:00"))
            await pub.flush()
            await relay.pass_once()
        assert pub.stats["dropped_backlog"] >= 1
        from app.intel.worker import ResearchWorker

        w = ResearchWorker(st, research, sf, consumer="w1", jobs=[])
        await publish_guard(research, 0, ["capture", "gaps", "outcomes", "maintenance"])
        rc.submit(mk_cycle(cycle_id="2026-11-01T13:00:00+00:00"))   # gets through once there is room again
        for _ in range(12):
            await w.consume_once(block_ms=0)
            await relay.pass_once()
            await pub.flush()
        gaps = await count(sf, DataQualityEvent, DataQualityEvent.kind.in_(("producer_dropped", "transport_gap")))
        assert gaps >= 1
    run_db(body)


# ---- the worker under the guard ---------------------------------------------------------------------------------------
async def _append(xs):
    xs.append(1)
    return {"ok": True}


def test_no_guard_decision_means_pause_and_nothing_runs():
    from app.intel.bus import MemoryBus
    from app.intel.models import DataQualityEvent
    from app.intel.worker import Job, ResearchWorker

    async def body(sf):
        bus = MemoryBus()
        await bus.add("sirb:intel:capture", msg(1))
        ran = []
        w = ResearchWorker(S(), bus, sf, consumer="w1", jobs=[Job("outcomes", lambda: True, 60.0, lambda: _append(ran))])
        assert await w.paused() is True
        assert await w.run_jobs_once() == [] and ran == []
        assert w.guard["fail_safe"] and w.skips == {"outcomes": 1}
        await w.flush_skips(force=True)
        assert await count(sf, DataQualityEvent, DataQualityEvent.kind == "research_skipped") == 1
        assert await bus.xlen("sirb:intel:capture") == 1             # waits, bounded; not consumed, not dropped
    run_db(body)


def test_stale_guard_decision_means_pause():
    from app.intel.bus import MemoryBus
    from app.intel.worker import ResearchWorker

    async def body(sf):
        bus = MemoryBus()
        await publish_guard(bus, 0, ["capture", "gaps", "outcomes"], at=time.time() - 3600)
        w = ResearchWorker(S(), bus, sf, consumer="w1", jobs=[])
        assert await w.paused() is True and "stale" in w.guard["reasons"][0]
    run_db(body)


def test_essential_level_keeps_capture_and_skips_lower_priorities_with_records():
    from app.intel.bus import MemoryBus
    from app.intel.models import DataQualityEvent
    from app.intel.worker import Job, ResearchWorker

    async def body(sf):
        bus = MemoryBus()
        await publish_guard(bus, 2, ["capture", "gaps", "maintenance"])
        ran = []
        jobs = [Job("outcomes", lambda: True, 60.0, lambda: _append(ran)),
                Job("smart_money", lambda: True, 60.0, lambda: _append(ran)),
                Job("daily", lambda: True, 60.0, lambda: _append(ran))]
        w = ResearchWorker(S(intel_research_profile="balanced"), bus, sf, consumer="w1", jobs=jobs)
        assert await w.paused() is False
        assert await w.run_jobs_once() == ["daily"]                   # maintenance (retention) still runs
        assert w.skips == {"outcomes": 1, "smart_money": 1}
        assert await count(sf, DataQualityEvent, DataQualityEvent.kind == "research_skipped") == 1
        # tap (early discovery) is not consumed at ESSENTIAL; capture is
        await bus.add("sirb:intel:tap", msg(1))
        await w.consume_once(block_ms=0)
        assert w.skips.get("early", 0) >= 1 and await bus.xlen("sirb:intel:tap") == 1
    run_db(body)


def test_research_redis_failure_pauses_the_stack_worker():
    from app.intel.bus import MemoryBus
    from app.intel.worker import ResearchWorker

    class Down(MemoryBus):
        async def get(self, key):
            raise ConnectionError("redis down")

    async def body(sf):
        w = ResearchWorker(S(), Down(), sf, consumer="w1", jobs=[])
        assert await w.paused() is True
        # outside the research stack (no guard required) the old behaviour is unchanged
        w2 = ResearchWorker(S(intel_guard_required=False), Down(), sf, consumer="w2", jobs=[])
        assert await w2.paused() is False
    run_db(body)


def test_guard_level_scales_the_cpu_budget():
    from app.intel import resources
    from app.intel.bus import MemoryBus
    from app.intel.worker import ResearchWorker

    async def body(sf):
        bus = MemoryBus()
        resources._BUDGET = resources.CpuBudget(0.5)
        try:
            w = ResearchWorker(S(), bus, sf, consumer="w1", jobs=[])
            await bus.set("sirb:intel:guard", json.dumps({"at": time.time(), "level": "SHED", "level_n": 1,
                                                          "allowed": ["capture"], "cpu_scale": 0.5}).encode())
            await w.guard_view()
            assert resources.budget().quota == 0.25
        finally:
            resources._BUDGET = None
    run_db(body)


def test_worker_status_reports_guard_skips_and_providers():
    from app.intel.bus import MemoryBus
    from app.intel.provider_budget import Governor
    from app.intel.worker import ResearchWorker

    async def body(sf):
        bus = MemoryBus()
        w = ResearchWorker(S(), bus, sf, consumer="w1", jobs=[])
        g = Governor("dexscreener", 4)
        g.acquire()
        w.governors.append(g)
        await w.guard_view()
        await w.beat()
        st = json.loads(await bus.get("sirb:intel:worker:status"))
        assert st["guard"]["level"] == "PAUSE" and st["providers"]["max_share"] == 0.25
    run_db(body)


# ---- compose isolation (deploy/research/research_preflight.py) ------------------------------------------------------
def rendered(*files, **env):
    e = {**pf.env_file(str(ROOT / ".env.research.example")), **env}
    c: dict = {}
    for f in files or ("docker-compose.research.yml",):
        part = pf.render(str(ROOT / f), e)
        for k, v in part.items():
            if isinstance(v, dict) and isinstance(c.get(k), dict):
                for sk, sv in v.items():
                    c[k][sk] = {**c[k][sk], **sv} if isinstance(sv, dict) and isinstance(c[k].get(sk), dict) else sv
            else:
                c[k] = v
    return c


def test_research_compose_passes_and_defaults_to_off():
    c = rendered()
    fail, warn = pf.check(c)
    assert fail == [] and warn == []
    w = c["services"]["intel-worker"]
    assert w["environment"]["INTEL_RESEARCH_PROFILE"] == "off" and w["environment"]["INTEL_GUARD_REQUIRED"] == "true"
    assert float(w["cpus"]) == 0.5 and 512 <= pf.mb(w["mem_limit"]) <= 768
    fail, _ = pf.check(rendered("docker-compose.research.yml", "docker-compose.research.slice.yml",
                                "docker-compose.research.handoff.yml"), handoff=True)
    assert fail == []


def test_worker_health_check_reads_the_heartbeat_file_without_starting_python():
    w = rendered()["services"]["intel-worker"]
    test = " ".join(w["healthcheck"]["test"])
    assert "python" not in test and "/tmp/worker.hb" in test
    assert w["environment"]["INTEL_WORKER_HEALTH_FILE"] == "/tmp/worker.hb"
    s = Settings(_env_file=None)
    assert f"-le {int(float(s.intel_worker_heartbeat_s) * 3 + 5)}" in test   # the same limit as --health


def test_research_limits_add_up_within_the_budget_and_the_slice():
    c = rendered()
    svc = {k: v for k, v in c["services"].items() if k != "research-init"}
    cpus = sum(float(s["cpus"]) for s in svc.values())
    mem = sum(pf.mb(s["mem_limit"]) for s in svc.values())
    slice_ = (ROOT / "deploy" / "research" / "sirb-research.slice").read_text()
    assert "CPUQuota=75%" in slice_ and "MemoryMax=1280M" in slice_ and "MemorySwapMax=0" in slice_
    assert cpus <= 1.15 and mem <= 1280, (cpus, mem)          # per-container caps; the slice bounds the sum at 0.75


@pytest.mark.parametrize("mutate,needle", [
    (lambda c: c["services"]["intel-worker"].update(ports=["127.0.0.1:9000:9000"]), "publishes a port"),
    (lambda c: c["services"]["research-guard"]["volumes"].append("/var/run/docker.sock:/var/run/docker.sock:ro"),
     "Docker socket"),
    (lambda c: c["services"]["intel-worker"].update(privileged=True), "privileged"),
    (lambda c: c["services"]["intel-worker"].update(cap_add=["SYS_ADMIN"]), "adds capabilities"),
    (lambda c: c["services"]["intel-worker"].update(network_mode="host"), "host network_mode"),
    (lambda c: c["services"]["intel-worker"].pop("mem_limit"), "no memory limit"),
    (lambda c: c["services"]["research-postgres"].pop("cpus"), "no CPU limit"),
    (lambda c: c["services"]["intel-worker"].update(memswap_limit="2g"), "may swap"),
    (lambda c: c["services"]["intel-worker"].update(read_only=False), "writable"),
    (lambda c: c["services"]["intel-worker"]["environment"].update(LIVE_PRIVATE_KEY="x"), "LIVE_PRIVATE_KEY"),
    (lambda c: c["services"]["intel-worker"]["environment"].update(INTEL_GUARD_REQUIRED="false"), "GUARD_REQUIRED"),
    (lambda c: c["services"]["intel-worker"]["environment"].update(
        DATABASE_URL="postgresql+asyncpg://alpha:pw@postgres:5432/alpha"), "research-postgres"),
    (lambda c: c["secrets"]["redis_intel"].update(file="./secrets/redis_intel.pw"), "secrets-research"),
    (lambda c: c["networks"]["research-data"].update(internal=False), "internal"),
    (lambda c: c["services"]["research-guard"].update(networks=["research-data", "research-egress"]),
     "research-data only"),
    (lambda c: c.update(name="alpha-scanner"), "project name"),
    (lambda c: c["services"]["intel-worker"].update(mem_limit="2g", memswap_limit="2g"), "outside"),
    (lambda c: c["services"]["research-postgres"].pop("logging"), "unbounded"),
])
def test_isolation_violations_fail(mutate, needle):
    c = copy.deepcopy(rendered())
    mutate(c)
    fail, _ = pf.check(c)
    assert any(needle in f for f in fail), fail


def test_profile_above_off_is_a_warning_and_relay_needs_handoff():
    _, warn = pf.check(rendered(INTEL_RESEARCH_PROFILE="minimal"))
    assert any("minimal" in w for w in warn)
    fail, _ = pf.check(rendered("docker-compose.research.yml", "docker-compose.research.handoff.yml"))
    assert any("Stage D" in f for f in fail)


def test_preflight_never_prints_a_secret_value(tmp_path, capsys):
    import sys

    import yaml

    c = rendered()
    c["services"]["intel-worker"]["environment"]["LIVE_PRIVATE_KEY"] = "5xTOPSECRETVALUE"
    p = tmp_path / "r.yml"
    p.write_text(yaml.safe_dump(c))
    argv = sys.argv
    sys.argv = ["x", str(p)]
    try:
        assert pf.main() == 1
    finally:
        sys.argv = argv
    out = capsys.readouterr().out
    assert "LIVE_PRIVATE_KEY" in out and "5xTOPSECRETVALUE" not in out


def test_research_redis_acl_users_are_least_privilege():
    s = (ROOT / "deploy" / "research" / "redis_start.sh").read_text()
    assert "--user default off" in s and "--maxmemory-policy noeviction" in s and '--save ""' in s
    for u in ("intel", "guard", "relay", "health"):
        assert f"--user {u} on" in s
    assert "-@dangerous -@admin" in s and "-@pubsub" in s
    relay_line = s[s.index("--user relay"):]
    assert '"~sirb:intel:capture"' in relay_line and "~gecko" not in relay_line
    # every stream production publishes must be relayable: without trades the relay failed on every XLEN
    # (2026-12-07, NoPermissionError) and the producer dropped tracker trades at its backlog cap
    from app.intel.guard import STREAM_WORKLOAD

    for stream in STREAM_WORKLOAD:
        assert f'"~sirb:intel:{stream}"' in relay_line, stream


# ---- research schema init ----------------------------------------------------------------------------------------------
def test_research_init_creates_tables_and_refuses_a_production_copy(tmp_path):
    from app.intel.research_init import init

    url = "sqlite+aiosqlite:///" + str(tmp_path / "r.db").replace("\\", "/")
    s = Settings(_env_file=None).model_copy(update={"database_url": url})
    r = asyncio.run(init(s))
    assert r["tables"] > 30

    async def add_user():
        from sqlalchemy import text
        from sqlalchemy.ext.asyncio import create_async_engine

        eng = create_async_engine(url)
        async with eng.begin() as c:
            cols = [row[1] for row in (await c.execute(text("PRAGMA table_info(users)"))).all()]
            notnull = {row[1]: row[3] for row in (await c.execute(text("PRAGMA table_info(users)"))).all()}
            vals = {k: (1 if k == "id" else "x") for k in cols if notnull[k] or k == "id"}
            await c.execute(text(f"INSERT INTO users ({', '.join(vals)}) VALUES ({', '.join(':' + k for k in vals)})"),
                            vals)
        await eng.dispose()
    asyncio.run(add_user())
    with pytest.raises(SystemExit, match="user / trading rows"):
        asyncio.run(init(s))


# ---- outcomes: absence must be confirmed (missing data is never a negative outcome) ----------------------------------
def test_batch_omission_is_confirmed_before_recording_absence():
    from app.intel.models import PriceObservation, SignalEvent
    from app.intel.outcomes import OutcomeTracker

    calls = []

    async def fetch(chain, addrs):
        calls.append(list(addrs))
        if len(addrs) > 1:                      # the batch answer leaves "B" out
            return {"A": {"price": 1.0, "liquidity": 10.0}}
        return {"B": {"price": 2.0, "liquidity": 5.0}}           # the single ask finds it

    async def body(sf):
        await _events(sf, ["A", "B"])
        t = OutcomeTracker(Settings(_env_file=None), sf, fetch)
        await t.run_once(T0 + timedelta(minutes=2))
        async with sf() as s:
            rows = {r.token_address: r.present for r in (await s.execute(select(PriceObservation))).scalars()}
        assert rows == {"A": True, "B": True} and calls[1] == ["B"]
    run_db(body)


def test_unconfirmed_absence_writes_no_row_and_records_a_gap():
    from app.intel.models import DataQualityEvent, PriceObservation
    from app.intel.outcomes import OutcomeTracker

    async def fetch(chain, addrs):
        if len(addrs) > 1:
            return {"A": {"price": 1.0, "liquidity": 10.0}}
        raise TimeoutError("provider slow")

    async def body(sf):
        await _events(sf, ["A", "B"])
        t = OutcomeTracker(Settings(_env_file=None), sf, fetch)
        await t.run_once(T0 + timedelta(minutes=2))
        async with sf() as s:
            rows = {r.token_address: r.present for r in (await s.execute(select(PriceObservation))).scalars()}
        assert rows == {"A": True}                                   # no "not present" row for B
        assert await count(sf, DataQualityEvent, DataQualityEvent.kind == "outcome_unconfirmed_absent") == 1
    run_db(body)


def test_research_quota_refusal_is_a_gap_not_an_absence():
    from app.intel.models import DataQualityEvent, PriceObservation
    from app.intel.outcomes import OutcomeTracker
    from app.intel.provider_budget import Governor

    async def fetch(chain, addrs):
        return {}

    async def body(sf):
        await _events(sf, ["A", "B"])
        t = OutcomeTracker(Settings(_env_file=None), sf, fetch)
        t.governor = Governor("dexscreener", 0)                     # allocation exhausted
        await t.run_once(T0 + timedelta(minutes=2))
        assert await count(sf, PriceObservation) == 0
        assert await count(sf, DataQualityEvent, DataQualityEvent.kind == "provider_error") == 1
    run_db(body)


def test_a_paused_window_is_data_unavailable_never_a_loss():
    from app.intel.outcomes import compute_horizon

    out = compute_horizon(1.0, 1000.0, T0, [], 3600)
    assert out["status"] == "DATA_UNAVAILABLE" and out["net_return_pct"] is None and out["rug"] is None


async def _events(sf, tokens):
    from tests.test_intel_outcomes import _event

    async with sf() as s:
        for a in tokens:
            s.add(_event(event_key=f"ev-{a}", token_address=a))
        await s.commit()


# ---- benchmark acceptance gates (bench/compare_single_vps.py) -----------------------------------------------------
def _run(deg, unacc=0, code=0, rss=150.0, backlog=20, hand=30.0, q=1.2):
    return {"profile": "minimal", "scanner_cycle_p95_degradation_pct_pooled": deg,
            "scanner_cycle_p95_degradation_pct_block_median": deg, "blocks": [{"degradation_pct": deg}] * 3,
            "handover_us": {"p95": hand}, "query_p95_ratio_block_median": q, "unaccounted": unacc,
            "max_backlog": backlog, "worker_exit_code": code, "worker": {"rss_mb": rss}, "scanner_errors": 0}


def test_benchmark_gates_use_repeated_runs_and_never_relax_the_5pct_target():
    import importlib

    cmp = importlib.import_module("bench.compare_single_vps")
    ok = cmp.evaluate([_run(1.0), _run(4.0), _run(30.0)])
    assert ok["degradation_pct_pooled_median"] == 4.0 and all(ok["performance_gates"].values())
    bad = cmp.evaluate([_run(6.0), _run(5.5), _run(2.0)])
    assert bad["performance_gates"]["scanner_p95_degradation_le_5pct"] is False
    assert cmp.evaluate([_run(1.0)])["safety_gates"]["repeated_runs"] is False          # one run is not evidence
    s = cmp.evaluate([_run(1.0, unacc=1), _run(1.0), _run(1.0)])["safety_gates"]
    assert s["no_silent_loss"] is False
    s = cmp.evaluate([_run(1.0, code=-9), _run(1.0, rss=700.0), _run(1.0, backlog=900)])["safety_gates"]
    assert not s["worker_no_crash_or_kill"] and not s["worker_rss_under_limit"] and not s["bounded_backlog"]


def test_shed_stream_backlog_does_not_throttle_allowed_passes():
    """2026-12-07: at SHED the tap (workload `early`) is not read, its age passed the 600 s queue-age health gate,
    and the worker throttled `outcomes` (the only price poller) for 68 minutes. A shed stream is listed, not judged;
    an allowed stream's age counts from when it became allowed, and a stuck allowed stream still throttles."""
    from app.intel.bus import Message, MemoryBus
    from app.intel.worker import Job, ResearchWorker

    async def body(sf):
        bus = MemoryBus()
        old = int((time.time() - 1800) * 1000)                 # left waiting for 30 min while shed
        bus._now_ms = lambda: old
        for i in range(3):
            await bus.add("sirb:intel:tap", Message("tap", f"t{i}", {}, epoch="e", seq=i + 1).fields())
        ran = []

        async def outcomes():
            ran.append(1)
            return {}
        w = ResearchWorker(S(intel_research_profile="balanced_v2"), bus, sf, consumer="w1",
                           jobs=[Job("outcomes", lambda: True, 60.0, outcomes)])
        await publish_guard(bus, 1, ["capture", "gaps", "outcomes", "maintenance"])            # SHED
        assert await w.run_jobs_once() == ["outcomes"] and ran == [1], w.health.throttled
        assert w.health.shed == ["tap", "trades"] and w.health.backlog["tap"] == 3
        assert w.health.oldest_age_s == 0.0 and w.status()["shed_streams"] == ["tap", "trades"]

        await publish_guard(bus, 0, ["capture", "gaps", "outcomes", "smart_money", "early", "alpha_v2",
                                     "maintenance"])                                            # NORMAL
        w.guard, w._gates_at = None, -1e9
        w.jobs[0].next_at = 0.0
        assert await w.run_jobs_once() == ["outcomes"]                 # the tap just became allowed: age ~0
        assert w.health.shed == [] and w.health.oldest_age_s < 5

        # still not drained 700 s after it was allowed: the gate throttles as before
        w._allowed_since = {k: v - 700 for k, v in w._allowed_since.items()}
        w.guard, w._gates_at = None, -1e9
        w.jobs[0].next_at = 0.0
        assert await w.run_jobs_once() == []
        assert w.health.throttled and "queue_oldest_age_s" in w.health.throttled
    run_db(body)
