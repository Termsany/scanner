"""Research worker resource profiles (Phase 9): profile resolution, validated CPU affinity, the in-process CPU
budget, limits that only ever shrink, the memory soft limit, and no effect on any other process."""

from __future__ import annotations

import asyncio

import pytest

from app.config import Settings
from app.intel import resources as R


def S(**kw):
    return Settings(_env_file=None).model_copy(update=kw)


def test_profiles_resolve_with_overrides_and_refuse_unknown_or_out_of_range():
    assert R.resolve(S()).name == "full" and R.resolve(S()).cpu_quota == 0
    b = R.resolve(S(intel_worker_profile="balanced"))
    assert b.cpu_quota == 0.5 and b.nice == 10
    o = R.resolve(S(intel_worker_profile="lean", intel_worker_cpu_quota=0.4))
    assert o.cpu_quota == 0.4 and o.nice == 19 and o.name == "lean+override"
    with pytest.raises(ValueError):
        R.resolve(S(intel_worker_profile="turbo"))
    with pytest.raises(ValueError):
        R.resolve(S(intel_worker_nice=-5))


def test_cpu_affinity_is_validated_against_the_cores_this_process_has():
    assert R.parse_affinity("", {0, 1}) == (None, "not requested")
    assert R.parse_affinity("1", {0, 1}) == ({1}, "applied")
    assert R.parse_affinity("2-3", {0, 1, 2, 3}) == ({2, 3}, "applied")
    want, why = R.parse_affinity("3", {0, 1})
    assert want is None and why.startswith("refused") and "[3]" in why     # no core 3 on this host
    assert R.parse_affinity("1", None)[1].startswith("refused: CPU affinity is not supported")
    assert R.parse_affinity("a,b", {0, 1})[1].startswith("refused: cannot parse")
    assert R.parse_affinity("0,1", {0, 1})[0] is None                       # same as now: nothing to change


def test_cpu_budget_sleeps_exactly_what_keeps_cpu_under_the_quota():
    t = {"cpu": 0.0, "wall": 0.0}
    b = R.CpuBudget(0.5, cpu=lambda: t["cpu"], clock=lambda: t["wall"])
    t.update(cpu=0.4, wall=0.4)                    # 0.4 s CPU in 0.4 s wall at a 0.5-core quota
    assert b.owed() == pytest.approx(0.4)          # sleep until wall = 0.8 s
    t.update(cpu=0.4, wall=1.0)
    assert b.owed() == 0.0
    assert R.CpuBudget(0.0).owed() == 0.0          # 0 = unbounded


def test_cpu_budget_wait_records_every_throttle():
    t = {"cpu": 0.0, "wall": 0.0}
    b = R.CpuBudget(0.5, cpu=lambda: t["cpu"], clock=lambda: t["wall"])
    t.update(cpu=0.01, wall=0.0)
    asyncio.run(b.wait())
    assert b.throttles == 1 and b.throttled_s == pytest.approx(0.02)


def test_apply_only_shrinks_limits_and_leaves_no_budget_for_the_full_profile(monkeypatch):
    s, rep = R.apply(S(intel_max_db_sessions=4, intel_db_pool_size=3, intel_batch_rows=500))
    assert s.intel_max_db_sessions == 2 and s.intel_db_pool_size == 2 and s.intel_batch_rows == 250
    assert R.budget() is None and rep["profile"] == "full"
    niced = []
    monkeypatch.setattr(R.os, "nice", lambda n: niced.append(n) or 19, raising=False)
    s2, rep2 = R.apply(S(intel_worker_profile="lean", intel_db_pool_size=1, intel_batch_rows=50))
    try:
        assert s2.intel_db_pool_size == 1 and s2.intel_batch_rows == 50     # already smaller: kept, never widened
        assert R.budget() is not None and R.budget().quota == 0.25
        assert rep2["limits"]["intel_worker_mem_soft_mb"] == 384
    finally:
        R._BUDGET = None


def test_pacer_in_other_processes_is_unaffected_and_in_the_worker_waits_on_the_budget():
    from app.intel.pace import Pacer

    assert R.budget() is None
    calls = []

    class FakeBudget:
        async def wait(self):
            calls.append(1)

    R._BUDGET = FakeBudget()
    try:
        asyncio.run(Pacer(slice_ms=0.0, pause_ms=0).pause())
    finally:
        R._BUDGET = None
    assert calls == [1]


def test_worker_skips_engine_passes_above_the_memory_soft_limit(monkeypatch):
    from app.intel import worker as W
    from app.intel.bus import MemoryBus

    w = W.ResearchWorker(S(intel_worker_mem_soft_mb=10, redis_url=None), MemoryBus(), None, consumer="t", jobs=[])

    async def ping():
        return 1.0

    async def backlog():
        return {}

    monkeypatch.setattr(w, "db_ping_ms", ping)
    monkeypatch.setattr(w, "backlog", backlog)
    monkeypatch.setattr(W, "_rss_mb", lambda: 50.0)
    assert asyncio.run(w.throttle_reason()) == "memory 50 MB > soft limit 10 MB"
    monkeypatch.setattr(W, "_rss_mb", lambda: 5.0)
    assert asyncio.run(w.throttle_reason()) is None
