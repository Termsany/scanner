"""Single-VPS telemetry: host readers (PSI, meminfo, statvfs, cgroup events), the production telemetry file, counter
deltas, provider budgets and circuit breakers, the storage measurement, and the research guard service end to end
(stale telemetry, publish, ledger)."""

from __future__ import annotations

import asyncio
import json
import os
import time

import pytest

from app.intel import hostmetrics as H
from app.intel import provider_budget as PB

PSI_CPU = "some avg10=12.50 avg60=8.00 avg300=4.00 total=123456\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
PSI_MEM = "some avg10=1.25 avg60=0.50 avg300=0.10 total=999\nfull avg10=0.40 avg60=0.10 avg300=0.00 total=5\n"
PSI_IO = "some avg10=3.00 avg60=2.00 avg300=1.00 total=42\nfull avg10=1.00 avg60=0.50 avg300=0.20 total=7\n"
MEMINFO = "MemTotal:        8093696 kB\nMemFree:          300000 kB\nMemAvailable:    3174400 kB\n" \
          "SwapTotal:       2097148 kB\nSwapFree:          50000 kB\n"


def fake_proc(tmp_path, psi=True):
    p = tmp_path / "proc"
    (p / "pressure").mkdir(parents=True)
    if psi:
        (p / "pressure" / "cpu").write_text(PSI_CPU)
        (p / "pressure" / "memory").write_text(PSI_MEM)
        (p / "pressure" / "io").write_text(PSI_IO)
    (p / "meminfo").write_text(MEMINFO)
    (p / "loadavg").write_text("0.85 0.70 0.60 1/300 1234\n")
    cg = tmp_path / "cg"
    cg.mkdir()
    (cg / "memory.events").write_text("low 0\nhigh 0\nmax 0\noom 0\noom_kill 2\n")
    return str(p), str(cg)


def test_parsers():
    p = H.parse_psi(PSI_CPU)
    assert p["some_avg10"] == 12.5 and p["full_avg10"] == 0.0 and p["some_total_us"] == 123456
    assert H.parse_psi("garbage\nsome avg10=x") == {}
    m = H.parse_meminfo(MEMINFO)
    assert round(m["MemAvailable"]) == 3100
    assert H.parse_kv("oom_kill 3\nbad line here\n") == {"oom_kill": 3.0}


def test_host_metrics_from_proc(tmp_path):
    proc, cg = fake_proc(tmp_path)
    m = H.host_metrics(proc, str(tmp_path), cg)
    assert m["psi_cpu_some_avg10"] == 12.5 and m["psi_cpu_full_avg10"] is None
    assert m["psi_mem_some_avg10"] == 1.25 and m["psi_mem_full_avg10"] == 0.4
    assert m["psi_io_some_avg10"] == 3.0 and m["psi_io_full_avg10"] == 1.0
    assert m["mem_available_mb"] == 3100.0 and m["swap_used_mb"] > 1900
    assert m["disk_free_gb"] is not None and m["disk_free_gb"] > 0
    assert m["own_oom_kill"] == 2.0 and m["load1"] == 0.85


def test_host_without_psi_is_unknown_not_zero(tmp_path):
    proc, cg = fake_proc(tmp_path, psi=False)
    m = H.host_metrics(proc, str(tmp_path), cg)
    assert m["psi_cpu_some_avg10"] is None and m["psi_mem_some_avg10"] is None and m["psi_io_some_avg10"] is None


def test_prod_telemetry_file(tmp_path):
    f = tmp_path / "prod.json"
    assert H.read_prod_telemetry(str(f)) == ({}, None)                     # missing: stale
    f.write_text("{not json")
    assert H.read_prod_telemetry(str(f)) == ({}, None)
    f.write_text(json.dumps({"at": 1000.0, "metrics": {"prod_pg_latency_ms": 0.4, "x": "str", "flag": True}}))
    m, age = H.read_prod_telemetry(str(f), now=1030.0)
    assert age == 30.0 and m == {"prod_pg_latency_ms": 0.4, "x": None, "flag": None}
    f.write_text(json.dumps({"at": 1000.0, "metrics": [1, 2]}))
    assert H.read_prod_telemetry(str(f)) == ({}, None)


def test_scanner_overdue_is_judged_against_its_own_gap_baseline():
    """scanner_runs gets its row when a cycle finishes: on a healthy day the gaps between finishes are 60 s at p50
    and ~180 s at p95 (Dec 2026: 27-29 % of gaps over 120 s), so a fixed 120 s made the guard shed ~300 times a day.
    The allowance is the 24 h p95 gap, held within 60..240 s."""
    assert H.scanner_overdue(170.0, 180.0) == 0.0             # a normal long cycle: not overdue
    assert H.scanner_overdue(500.0, 180.0) == 320.0           # stalled: counted beyond the normal gap
    assert H.scanner_overdue(500.0, 900.0) == 260.0           # a degraded baseline cannot widen past 240 s
    assert H.scanner_overdue(100.0, None) == 40.0             # no baseline: the strict 60 s end
    assert H.scanner_overdue(100.0, 10.0) == 40.0
    assert H.scanner_overdue(None, 180.0) is None             # unknown stays unknown (the guard pauses)


def test_derive_prod_engine_heartbeat_and_scanner_overdue():
    base = {"telemetry_version": 2.0, "prod_pg_latency_ms": 0.5, "prod_scanner_cycle_ratio": 1.0,
            "prod_scanner_last_finish_age_s": 170.0, "prod_scanner_gap_p95_s": 180.0}
    d = H.derive_prod({**base, "prod_engines": 2.0, "prod_engine_heartbeat_age_s": 45.0}, H.Deltas())
    assert d["prod_heartbeat_age_s"] == 45.0 and d["prod_scanner_overdue_s"] == 0.0
    # an enabled engine without a readable heartbeat: unknown, never healthy
    d = H.derive_prod({**base, "prod_engines": 2.0, "prod_engine_heartbeat_age_s": None}, H.Deltas())
    assert d["prod_heartbeat_age_s"] is None
    # the engine probe failed outright: unknown too
    assert H.derive_prod(dict(base), H.Deltas())["prod_heartbeat_age_s"] is None
    # no enabled account: the scanner's overdue time stands in (never left empty)
    d = H.derive_prod({**base, "prod_scanner_last_finish_age_s": 400.0, "prod_engines": 0.0,
                       "prod_engine_heartbeat_age_s": None}, H.Deltas())
    assert d["prod_heartbeat_age_s"] == d["prod_scanner_overdue_s"] == 220.0
    # exporter v1 (no telemetry_version): its prod_heartbeat_age_s was the scanner's last-finish age
    d = H.derive_prod({"prod_heartbeat_age_s": 170.0}, H.Deltas())
    assert d["prod_heartbeat_age_s"] == 170.0 and d["prod_scanner_overdue_s"] == 110.0


def test_guard_stays_normal_through_normal_scanner_gaps_and_sheds_on_a_stall():
    """Replay of a healthy scanner (finishes 60 s apart, every third gap 180 s) through the v2 metrics: no shed.
    A real stall still escalates, and a live engine that misses two beats still sheds at 120 s."""
    from app.intel import guard as G

    g = G.Guard(profile="balanced", cfg=G.GuardConfig(cooldown_s=0.0, recover_samples=1))
    healthy = {"psi_cpu_some_avg10": 5.0, "psi_mem_some_avg10": 0.0, "psi_mem_full_avg10": 0.0,
               "psi_io_some_avg10": 1.0, "psi_io_full_avg10": 0.0, "mem_available_mb": 2800.0, "disk_free_gb": 30.0,
               "prod_pg_latency_ms": 0.5, "prod_redis_latency_ms": 0.3, "prod_api_latency_ms": 10.0,
               "prod_scanner_cycle_ratio": 1.0, "prod_restarts_delta": 0.0, "prod_oom_delta": 0.0,
               "research_storage_share": 0.1}
    fresh = {"host": 0.0, "prod": 5.0, "research": 0.0}
    t = 0.0
    for _ in range(4):
        g.step({**healthy, "prod_heartbeat_age_s": 30.0, "prod_scanner_overdue_s": 0.0}, t, fresh)
        t += 30
    assert g.level == 0
    gaps = [60.0, 60.0, 180.0] * 40
    levels = set()
    for gap in gaps:
        for age in range(0, int(gap), 30):              # a guard sample every 30 s inside each gap
            raw = {"telemetry_version": 2.0, "prod_scanner_last_finish_age_s": float(age),
                   "prod_scanner_gap_p95_s": 180.0, "prod_engines": 2.0,
                   "prod_engine_heartbeat_age_s": float(age % 60 + 5)}
            d = H.derive_prod(raw, H.Deltas())
            levels.add(g.step({**healthy, "prod_heartbeat_age_s": d["prod_heartbeat_age_s"],
                               "prod_scanner_overdue_s": d["prod_scanner_overdue_s"]}, t, fresh)["level"])
            t += 30
    assert levels == {"NORMAL"}, levels
    stalled = H.derive_prod({"telemetry_version": 2.0, "prod_scanner_last_finish_age_s": 450.0,
                             "prod_scanner_gap_p95_s": 180.0, "prod_engines": 2.0,
                             "prod_engine_heartbeat_age_s": 20.0}, H.Deltas())
    assert g.step({**healthy, **{k: stalled[k] for k in ("prod_heartbeat_age_s", "prod_scanner_overdue_s")}},
                  t, fresh)["level"] == "ESSENTIAL"
    g2 = G.Guard(profile="balanced", cfg=G.GuardConfig(cooldown_s=0.0, recover_samples=1))
    for i in range(4):
        g2.step({**healthy, "prod_heartbeat_age_s": 30.0, "prod_scanner_overdue_s": 0.0}, float(i), fresh)
    assert g2.level == 0
    d = g2.step({**healthy, "prod_heartbeat_age_s": 130.0, "prod_scanner_overdue_s": 0.0}, 10.0, fresh)
    assert d["level"] == "SHED" and "prod_heartbeat_age_s=130.0 (SHED)" in d["reasons"]


def test_counter_deltas_and_resets():
    d = H.Deltas()
    assert d("r", 5) == 0.0           # first sample is the baseline
    assert d("r", 7) == 2.0
    assert d("r", 1) == 0.0           # container recreated: counter reset, not negative
    assert d("r", None) is None
    out = H.derive_prod({"prod_restarts_total": 3, "prod_oom_total": 0, "prod_pg_latency_ms": 1.0}, H.Deltas())
    assert out["prod_restarts_delta"] == 0.0 and out["prod_pg_latency_ms"] == 1.0
    assert out["research_restarts_delta"] is None


# ---- provider budgets ------------------------------------------------------------------------------------------------
def test_static_allocations_are_conservative():
    for name, a in PB.ALLOCATIONS.items():
        if a.limit_per_min is None:
            assert a.research_per_min == 0, name           # unknown limit: research gets nothing
        else:
            assert a.research_per_min <= 0.1 * a.limit_per_min, name
    for name in ("helius", "pumpportal", "birdeye", "jupiter"):
        assert PB.research_allocation(name) == 0
    assert PB.research_allocation("unknown-provider") == 0


def test_governor_refuses_without_waiting_and_counts():
    clock = [600.0]
    g = PB.Governor("dexscreener", 3, clock=lambda: clock[0])
    for _ in range(3):
        g.acquire()
    assert g.share() == 1.0
    with pytest.raises(PB.QuotaRefused):
        g.acquire()                                         # rate-limit exhaustion: refused at once, counted
    assert g.refused["quota"] == 1
    clock[0] += 60
    g.acquire()                                             # next minute
    assert g.share() == round(1 / 3, 3)
    assert PB.quota_share([g, PB.Governor("helius", 0)]) == g.share()


def test_circuit_breaker_open_half_open_and_backoff():
    t = [0.0]
    b = PB.CircuitBreaker(threshold=3, open_s=60.0, max_open_s=240.0, clock=lambda: t[0])
    b.failure()
    b.failure(rate_limited=True)                           # a 429 counts double
    assert b.state == "OPEN" and not b.allow()
    t[0] = 61.0
    assert b.allow() and b.state == "HALF_OPEN"
    b.failure()                                            # failed probe: open again, twice as long
    assert b.state == "OPEN" and b.cur_open_s == 120.0
    t[0] = 61.0 + 121.0
    assert b.allow()
    b.success()
    assert b.state == "CLOSED" and b.failures == 0
    g = PB.Governor("dexscreener", 10, breaker=PB.CircuitBreaker(threshold=1, clock=lambda: t[0]))
    g.breaker.failure()
    with pytest.raises(PB.BreakerOpen):
        g.acquire()
    assert g.refused["breaker"] == 1 and g.snapshot()["breaker"]["state"] == "OPEN"


# ---- storage ----------------------------------------------------------------------------------------------------------
def test_storage_measure_on_sqlite():
    from app.intel import storage_guard as SG
    from tests.intel_helpers import run_db

    async def body(sf):
        async with sf() as s:
            r = await SG.measure(s, 5.0)
        assert r["db_bytes"] > 0 and r["log_bound_bytes"] == int(SG.log_bound_mb() * 1e6)
        assert 0 < r["share"] < 1 and r["budget_bytes"] == 5_000_000_000
        async with sf() as s:
            tiny = await SG.measure(s, 0.0001)
        assert tiny["share"] > 1                       # over budget is reported as such
    run_db(body)


# ---- the guard service ------------------------------------------------------------------------------------------------
def _svc(tmp_path, sf, bus, profile="minimal", telemetry=True):
    from app.config import Settings
    from app.intel.guard_service import GuardService

    proc, cg = fake_proc(tmp_path)
    tf = tmp_path / "prod.json"
    if telemetry:
        tf.write_text(json.dumps({"at": time.time(), "metrics": {
            "prod_pg_latency_ms": 0.5, "prod_redis_latency_ms": 0.2, "prod_api_latency_ms": 15.0,
            "prod_scanner_cycle_ratio": 1.0, "prod_heartbeat_age_s": 20.0, "prod_restarts_total": 0,
            "prod_oom_total": 0, "research_restarts_total": 0, "research_oom_total": 0}}))
    s = Settings(_env_file=None).model_copy(update={
        "intel_research_profile": profile, "intel_guard_telemetry_file": str(tf), "intel_guard_disk_path": str(tmp_path),
        "intel_guard_health_file": str(tmp_path / "guard.hb"), "intel_guard_cooldown_s": 0.0,
        "intel_guard_recover_samples": 1})
    return GuardService(s, bus, sf, proc=proc, cgroup=cg)


def test_guard_service_stale_telemetry_publishes_pause_and_records_it(tmp_path):
    from sqlalchemy import select

    from app.intel.bus import MemoryBus
    from app.intel.models import DataQualityEvent
    from tests.intel_helpers import run_db

    async def body(sf):
        bus = MemoryBus()
        svc = _svc(tmp_path, sf, bus, telemetry=False)
        d = await svc.tick()
        assert d["level"] == "PAUSE" and any("prod telemetry missing" in r for r in d["reasons"])
        pub = json.loads(await bus.get("sirb:intel:guard"))
        assert pub["level"] == "PAUSE"
        async with sf() as s:
            rows = (await s.execute(select(DataQualityEvent).where(
                DataQualityEvent.kind.in_(("guard_transition", "guard_state"))))).scalars().all()
        assert rows and rows[0].detail["level"] == "PAUSE"
        assert json.loads((tmp_path / "guard.hb").read_text())["level"] == "PAUSE"
    run_db(body)


def test_guard_service_climbs_to_normal_with_good_telemetry(tmp_path):
    from app.intel.bus import MemoryBus
    from tests.intel_helpers import run_db

    async def body(sf):
        bus = MemoryBus()
        svc = _svc(tmp_path, sf, bus)
        levels = []
        for _ in range(5):
            levels.append((await svc.tick())["level"])
        assert levels[0] in ("PAUSE", "ESSENTIAL") and levels[-1] == "NORMAL"
        pub = json.loads(await bus.get("sirb:intel:guard"))
        assert pub["allowed"] == ["capture", "gaps", "outcomes", "maintenance"]
        assert pub["metrics"]["research_storage_share"] is not None
    run_db(body)


def test_guard_service_queue_overflow_sheds(tmp_path):
    from app.intel.bus import Message, MemoryBus
    from tests.intel_helpers import run_db

    async def body(sf):
        bus = MemoryBus()
        svc = _svc(tmp_path, sf, bus, profile="balanced")
        for _ in range(5):
            await svc.tick()
        for i in range(1100):
            await bus.add("sirb:intel:capture", Message("capture", f"k{i}", {}, epoch="e", seq=i + 1).fields())
        d = await svc.tick()
        assert d["level"] == "ESSENTIAL" and any("research_queue_depth" in r for r in d["reasons"])
    run_db(body)


def test_guard_service_shed_stream_backlog_does_not_lock_pause(tmp_path):
    """Stage F, 2026-12-07: the discovery tap is drained only at NORMAL (workload `early`). Its entries aged past
    600 s while the guard climbed from PAUSE, so the queue-age rule held PAUSE forever and nothing was drained.
    A shed stream must not count, and a stream's age counts only from when it became allowed."""
    from app.intel.bus import Message, MemoryBus
    from tests.intel_helpers import run_db

    async def body(sf):
        bus = MemoryBus()
        svc = _svc(tmp_path, sf, bus, profile="balanced_v2")
        old = int((time.time() - 1800) * 1000)              # 30 min old, left behind while research was paused
        bus._now_ms = lambda: old
        for i, kind in enumerate(("capture", "tap", "tap")):
            await bus.add(f"sirb:intel:{kind}", Message(kind, f"k{i}", {}, epoch="e", seq=i + 1).fields())
        levels = []
        for _ in range(5):
            d = await svc.tick()
            levels.append(d["level"])
        assert levels[-1] == "NORMAL", levels                # before the fix: PAUSE on every tick
        assert d["metrics"]["research_queue_depth"] == 3.0 and d["metrics"]["research_queue_shed_depth"] == 0.0
        # while PAUSE, nothing was counted as backlog; the shed tap was reported apart
        assert "alpha_v2" in d["allowed"]

        # the worker never drains: once allowed long enough, the age rule still escalates
        svc._active_since = {k: v - 700 for k, v in svc._active_since.items()}
        d = await svc.tick()
        assert d["level"] == "PAUSE" and any("research_queue_oldest_s" in r for r in d["reasons"])
        d = await svc.tick()                                # now shed: the backlog no longer holds PAUSE
        assert d["metrics"]["research_queue_oldest_s"] == 0.0
        assert d["metrics"]["research_queue_shed_depth"] == 3.0
    run_db(body)


def test_guard_service_health_check(tmp_path, monkeypatch):
    from app.intel import guard_service

    hb = tmp_path / "g.hb"
    monkeypatch.setenv("INTEL_GUARD_HEALTH_FILE", str(hb))
    assert guard_service.main(["--health"]) == 1
    hb.write_text(json.dumps({"at": time.time(), "level": "PAUSE"}))
    assert guard_service.main(["--health"]) == 0
    hb.write_text(json.dumps({"at": time.time() - 3600, "level": "PAUSE"}))
    assert guard_service.main(["--health"]) == 1


def test_exporter_is_stdlib_only_and_never_writes_production():
    """deploy/research/prod_telemetry.py: standard library imports only; no write SQL; atomic file output."""
    from pathlib import Path

    src = (Path(__file__).resolve().parents[2] / "deploy" / "research" / "prod_telemetry.py").read_text()
    imports = {line.split()[1].split(".")[0] for line in src.splitlines() if line.startswith(("import ", "from "))}
    assert imports <= {"__future__", "json", "os", "re", "statistics", "subprocess", "sys", "tempfile", "time",
                       "urllib"}, imports
    low = src.lower()
    for verb in ("insert ", "update ", "delete ", "drop ", "alter ", "truncate ", "flushall", "config set"):
        assert verb not in low, verb
    assert "os.replace" in src


def _exporter():
    import importlib.util
    from pathlib import Path

    p = Path(__file__).resolve().parents[2] / "deploy" / "research" / "prod_telemetry.py"
    spec = importlib.util.spec_from_file_location("prod_telemetry_under_test", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_exporter_finds_the_api_port_from_docker_not_a_fixed_8000(monkeypatch):
    E = _exporter()
    monkeypatch.setattr(E, "API", "")
    calls = []

    def fake_run(args, timeout=20):
        calls.append(args)
        if args[:2] == ["docker", "ps"]:
            return "abc123\n"
        if args[:2] == ["docker", "port"]:
            return "127.0.0.1:8300\n"
        raise AssertionError(args)
    monkeypatch.setattr(E, "run", fake_run)
    assert E.api_url() == "http://127.0.0.1:8300/healthz"
    monkeypatch.setattr(E, "API", "http://127.0.0.1:9999/healthz")
    assert E.api_url() == "http://127.0.0.1:9999/healthz"


def test_exporter_engine_heartbeats_and_scanner_gap(monkeypatch):
    E = _exporter()
    monkeypatch.setattr(E, "container", lambda project, service: "pg")
    out = {"q": ""}
    monkeypatch.setattr(E, "psql", lambda cid, *c: out["q"])
    m: dict = {}
    out["q"] = "2|2|45.26\n"
    E.engine_metrics(m)
    assert m == {"prod_engines": 2, "prod_engine_heartbeat_age_s": 45.3}
    out["q"] = "2|1|30\n"                                     # one enabled account never wrote a heartbeat
    E.engine_metrics(m)
    assert m["prod_engine_heartbeat_age_s"] is None
    out["q"] = "0|0|\n"
    E.engine_metrics(m)
    assert m["prod_engines"] == 0 and m["prod_engine_heartbeat_age_s"] is None
    m = {}
    out["q"] = "Timing is on.\n"
    monkeypatch.setattr(E, "psql", lambda cid, *c: "Time: 0.4 ms\n" if "select 1" in c else "120|130|170.04|179.6\n")
    E.pg_metrics(m)
    assert m == {"prod_pg_latency_ms": 0.4, "prod_scanner_cycle_ratio": 0.923,
                 "prod_scanner_last_finish_age_s": 170.0, "prod_scanner_gap_p95_s": 179.6}
    assert "prod_heartbeat_age_s" not in m                     # v2 no longer reports the scanner under that name


def test_exporter_oom_unknown_is_null_never_zero(monkeypatch, tmp_path):
    E = _exporter()
    monkeypatch.setattr(E, "oom_kills", lambda cid: {"a": 0, "b": None}[cid])

    def fake_run(args, timeout=20):
        if args[:3] == ["docker", "ps", "-aq"]:
            return "a\nb\ninit\n"
        if args[:2] == ["docker", "inspect"]:
            return "0\n0\n0\n"
        if args[:3] == ["docker", "ps", "-q"]:
            return "a\nb\n"
        raise AssertionError(args)
    monkeypatch.setattr(E, "run", fake_run)
    m: dict = {}
    E.restart_metrics(m)
    assert m["prod_restarts_total"] == 0 and m["prod_oom_total"] is None
    monkeypatch.setattr(E, "oom_kills", lambda cid: 0)
    m = {}
    E.restart_metrics(m)
    assert m["prod_oom_total"] == 0 and m["research_oom_total"] == 0
