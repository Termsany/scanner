"""Single-VPS research guard (app.intel.guard): profiles, priorities, thresholds, hysteresis, cooldowns, flapping,
stale telemetry. Protection tests: CPU / memory / IO / disk pressure, database slowdown, Redis latency, restarts and
OOM, storage, queue overflow, provider quota exhaustion. Everything acts on research only."""

from __future__ import annotations

import pytest

from app.intel import guard as G

FRESH = {"host": 0.0, "prod": 5.0, "research": 0.0}


def healthy(**over):
    m = {"psi_cpu_some_avg10": 5.0, "psi_mem_some_avg10": 0.0, "psi_mem_full_avg10": 0.0, "psi_io_some_avg10": 2.0,
         "psi_io_full_avg10": 0.5, "mem_available_mb": 2800.0, "disk_free_gb": 30.0, "prod_pg_latency_ms": 0.5,
         "prod_redis_latency_ms": 0.3, "prod_api_latency_ms": 20.0, "prod_scanner_cycle_ratio": 1.0,
         "prod_heartbeat_age_s": 30.0, "prod_scanner_overdue_s": 0.0, "prod_restarts_delta": 0.0, "prod_oom_delta": 0.0,
         "research_restarts_delta": 0.0, "research_oom_delta": 0.0, "research_storage_share": 0.2,
         "research_queue_depth": 3.0, "research_queue_oldest_s": 2.0, "provider_quota_share": 0.1}
    m.update(over)
    return m


def fast(profile="balanced", **cfg):
    c = {"cooldown_s": 60.0, "recover_samples": 2, "flap_window_s": 3600.0, "flap_max": 6, "flap_hold_s": 600.0,
         "stale_s": 120.0}
    c.update(cfg)
    return G.Guard(profile=profile, cfg=G.GuardConfig(**c))


def settle(g, now=0.0, step=60.0, n=12):
    """Healthy samples until the guard is at NORMAL; returns the time reached."""
    t = now
    for _ in range(n):
        g.step(healthy(), t, FRESH)
        t += step
    return t


# ---- profiles and priorities ----------------------------------------------------------------------------------------
def test_default_profile_is_off_and_off_runs_nothing():
    from app.config import Settings

    assert Settings(_env_file=None).intel_research_profile == "off"
    assert G.allowed_set("off", 0) == []
    d = G.Guard().step(healthy(), 0.0, FRESH)
    assert d["level"] == "PAUSE" and d["allowed"] == [] and d["cpu_scale"] == 0.0
    s = G.profile_settings("off")
    assert not any(v for k, v in s.items() if k.endswith("_enabled"))


def test_unknown_profile_is_refused():
    with pytest.raises(ValueError):
        G.check_profile("turbo")


def test_priority_order_and_profile_scope():
    assert list(G.WORKLOADS) == ["capture", "gaps", "outcomes", "smart_money", "early", "alpha_v2", "backtest"]
    assert G.allowed_set("minimal", 0) == ["capture", "gaps", "outcomes", "maintenance"]
    assert G.allowed_set("balanced", 0) == ["capture", "gaps", "outcomes", "smart_money", "early", "maintenance"]
    assert "backtest" in G.allowed_set("extended", 0) and "alpha_v2" in G.allowed_set("extended", 0)
    # each level sheds from the bottom of the priority list
    assert G.allowed_set("extended", 1) == ["capture", "gaps", "outcomes", "maintenance"]
    assert G.allowed_set("extended", 2) == ["capture", "gaps", "maintenance"]
    assert G.allowed_set("extended", 3) == ["gaps"]          # the ledger survives a pause


def test_profile_settings_never_enable_trading_or_paid_paths():
    for p in G.PROFILES:
        s = G.profile_settings(p)
        assert s["intel_quotes_enabled"] is False and s["intel_sm_sync_enabled"] is False
        assert not any("live" in k or "private" in k for k in s)
    assert G.profile_settings("minimal")["intel_alpha_v2_enabled"] is False
    assert G.profile_settings("extended")["intel_alpha_v2_enabled"] is True


# ---- fail safe -------------------------------------------------------------------------------------------------------
def test_starts_paused_and_climbs_one_level_per_cooldown():
    g = fast()
    levels = [g.step(healthy(), t * 30.0, FRESH)["level"] for t in range(12)]
    assert levels[0] == "PAUSE"
    # never skips a level on the way down
    seen = [lv for i, lv in enumerate(levels) if i == 0 or lv != levels[i - 1]]
    assert seen == ["PAUSE", "ESSENTIAL", "SHED", "NORMAL"]


@pytest.mark.parametrize("ages,needle", [
    ({"host": 0.0, "research": 0.0}, "prod telemetry missing"),
    ({"host": 0.0, "prod": 500.0, "research": 0.0}, "prod telemetry 500s old"),
    ({"host": 0.0, "prod": 5.0}, "research telemetry missing"),
])
def test_stale_or_missing_telemetry_pauses(ages, needle):
    g = fast()
    t = settle(g)
    d = g.step(healthy(), t, ages)
    assert d["level"] == "PAUSE" and any(needle in r for r in d["stale"])


def test_unknown_required_metric_pauses_never_healthy():
    g = fast()
    t = settle(g)
    m = healthy()
    m["psi_mem_some_avg10"] = None          # e.g. a kernel without PSI
    d = g.step(m, t, FRESH)
    assert d["level"] == "PAUSE" and "psi_mem_some_avg10 unknown" in d["stale"]


def test_worker_view_missing_or_stale_decision_is_pause():
    v = G.worker_view(None, 1000.0, 60.0)
    assert v["level_n"] == 3 and v["fail_safe"] and v["allowed"] == ["gaps"]
    v = G.worker_view({"at": 900.0, "level": "NORMAL", "level_n": 0, "allowed": ["capture"]}, 1000.0, 60.0)
    assert v["level_n"] == 3 and "stale" in v["reasons"][0]
    v = G.worker_view({"at": 990.0, "level": "NORMAL", "level_n": 0, "allowed": ["capture"]}, 1000.0, 60.0)
    assert v["level_n"] == 0 and not v["fail_safe"]
    assert G.worker_view({"at": "garbage"}, 1000.0, 60.0)["level_n"] == 3


# ---- protection: pressure on the host and on production ---------------------------------------------------------------
@pytest.mark.parametrize("metric,value,level", [
    ("psi_cpu_some_avg10", 45.0, "SHED"), ("psi_cpu_some_avg10", 65.0, "ESSENTIAL"),
    ("psi_cpu_some_avg10", 90.0, "PAUSE"),
    ("psi_mem_some_avg10", 12.0, "ESSENTIAL"), ("psi_mem_full_avg10", 6.0, "PAUSE"),
    ("mem_available_mb", 1200.0, "SHED"), ("mem_available_mb", 600.0, "PAUSE"),
    ("psi_io_some_avg10", 40.0, "ESSENTIAL"), ("psi_io_full_avg10", 25.0, "PAUSE"),
    ("disk_free_gb", 10.0, "SHED"), ("disk_free_gb", 4.0, "PAUSE"),
    ("prod_pg_latency_ms", 60.0, "ESSENTIAL"), ("prod_pg_latency_ms", 150.0, "PAUSE"),      # database slowdown
    ("prod_redis_latency_ms", 25.0, "ESSENTIAL"), ("prod_redis_latency_ms", 80.0, "PAUSE"),
    ("prod_api_latency_ms", 300.0, "SHED"), ("prod_api_latency_ms", 1500.0, "PAUSE"),
    ("prod_scanner_cycle_ratio", 1.2, "SHED"), ("prod_scanner_cycle_ratio", 1.6, "PAUSE"),
    ("prod_heartbeat_age_s", 130.0, "SHED"), ("prod_heartbeat_age_s", 400.0, "PAUSE"),   # a live engine missed beats
    ("prod_scanner_overdue_s", 130.0, "SHED"), ("prod_scanner_overdue_s", 400.0, "PAUSE"),  # scanner past its gap
    ("prod_restarts_delta", 1.0, "PAUSE"), ("prod_oom_delta", 1.0, "PAUSE"),
    ("research_restarts_delta", 1.0, "SHED"), ("research_oom_delta", 1.0, "ESSENTIAL"),
    ("research_storage_share", 0.72, "SHED"), ("research_storage_share", 0.9, "ESSENTIAL"),
    ("research_storage_share", 0.96, "PAUSE"),
    ("research_queue_depth", 1200.0, "ESSENTIAL"), ("research_queue_oldest_s", 700.0, "PAUSE"),  # queue overflow
    ("provider_quota_share", 0.9, "SHED"), ("provider_quota_share", 1.2, "PAUSE"),          # quota exhaustion
])
def test_each_pressure_escalates_immediately(metric, value, level):
    g = fast()
    t = settle(g)
    assert g.level == 0
    d = g.step(healthy(**{metric: value}), t, FRESH)
    assert d["level"] == level and d["changed"] and any(metric in r for r in d["reasons"])
    assert "research only" in d["scope"]


def test_hysteresis_holds_until_past_the_exit_value():
    g = fast(recover_samples=1, cooldown_s=0.0)
    t = settle(g)
    assert g.step(healthy(psi_cpu_some_avg10=42.0), t, FRESH)["level"] == "SHED"
    # back under the threshold (40) but not under the exit value (40 x 0.8 = 32): stays SHED
    for i in range(5):
        assert g.step(healthy(psi_cpu_some_avg10=35.0), t + 60 * (i + 1), FRESH)["level"] == "SHED"
    assert g.step(healthy(psi_cpu_some_avg10=30.0), t + 600, FRESH)["level"] == "NORMAL"


def test_lower_is_worse_hysteresis():
    g = fast(recover_samples=1, cooldown_s=0.0)
    t = settle(g)
    assert g.step(healthy(mem_available_mb=1400.0), t, FRESH)["level"] == "SHED"
    assert g.step(healthy(mem_available_mb=1700.0), t + 60, FRESH)["level"] == "SHED"     # exit at 1500/0.8 = 1875
    assert g.step(healthy(mem_available_mb=1900.0), t + 120, FRESH)["level"] == "NORMAL"


def test_recovery_needs_cooldown_and_calm_samples_and_is_stepwise():
    g = fast(cooldown_s=300.0, recover_samples=3)
    t = settle(g, n=40, step=60.0)
    assert g.step(healthy(prod_pg_latency_ms=500.0), t, FRESH)["level"] == "PAUSE"
    out = []
    for i in range(1, 30):
        out.append((i * 60, g.step(healthy(), t + i * 60, FRESH)["level"]))
    first_change = next(s for s, lv in out if lv != "PAUSE")
    assert first_change >= 300                    # not before the cooldown
    seq = [lv for i, (_, lv) in enumerate(out) if i == 0 or lv != out[i - 1][1]]
    assert seq == ["PAUSE", "ESSENTIAL", "SHED", "NORMAL"]


def test_throttle_flapping_holds_the_level():
    g = fast(cooldown_s=0.0, recover_samples=1, flap_window_s=3600.0, flap_max=4, flap_hold_s=1800.0)
    t = settle(g)
    flaps = 0
    d = {}
    for i in range(12):            # a metric that keeps crossing and clearing the PAUSE threshold
        bad = i % 2 == 0
        d = g.step(healthy(prod_redis_latency_ms=80.0 if bad else 0.1), t + i * 10, FRESH)
        flaps += 1 if d["changed"] else 0
    assert d["flapping"] and d["hold_until"] is not None
    before = g.transitions
    # while held, healthy samples do not bring research back
    for i in range(1, 10):
        g.step(healthy(), t + 200 + i * 60, FRESH)
    assert g.level == 3 and g.transitions == before
    # after the hold it recovers (stepwise)
    lv = [g.step(healthy(), t + 2200 + i * 60, FRESH)["level"] for i in range(6)]
    assert lv[-1] == "NORMAL"


def test_level_scales_research_cpu():
    assert G.LEVEL_CPU_SCALE == {0: 1.0, 1: 0.5, 2: 0.25, 3: 0.0}
    g = fast()
    t = settle(g)
    assert g.step(healthy(), t, FRESH)["cpu_scale"] == 1.0
    assert g.step(healthy(psi_cpu_some_avg10=45.0), t + 1, FRESH)["cpu_scale"] == 0.5


def test_rules_table_is_complete_for_the_docs():
    names = {r["metric"] for r in G.rules_table()}
    for need in ("psi_cpu_some_avg10", "psi_mem_some_avg10", "psi_io_some_avg10", "disk_free_gb",
                 "prod_pg_latency_ms", "prod_redis_latency_ms", "prod_scanner_cycle_ratio", "prod_api_latency_ms",
                 "prod_heartbeat_age_s", "prod_scanner_overdue_s", "research_queue_depth", "research_queue_oldest_s", "provider_quota_share",
                 "prod_restarts_delta", "prod_oom_delta", "research_storage_share"):
        assert need in names
