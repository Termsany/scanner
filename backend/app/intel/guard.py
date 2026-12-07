"""Single-VPS resource guard for the research stack (docs/intelligence/SINGLE_VPS_ARCHITECTURE.md).

Pure logic, no I/O: `Guard.step(metrics, now)` turns host, production and research telemetry into a research
LEVEL. The guard service (app.intel.guard_service) collects the metrics and publishes the decision; the research
worker obeys it. Nothing here can slow, pause or reconfigure the scanner, the API, paper or live trading: every
action narrows what RESEARCH may do.

Workload profiles (INTEL_RESEARCH_PROFILE, default OFF) decide what research may run at all; the level decides how
much of that is allowed right now. Workloads, in priority order (1 is kept longest):

    1 capture      point-in-time capture of the scanner's candidates (the hand-over stream)
    2 gaps         gap, throttle and skip records (the ledger; kept even when paused)
    3 outcomes     price follow-up of tracked events
    4 smart_money  Smart Money V2 passes
    5 early        early discovery / manipulation (the discovery-tap stream)
    6 alpha_v2     Alpha V2 shadow evaluation
    7 backtest     backtests and reports

Levels: NORMAL (everything the profile allows) -> SHED (priorities 1-3) -> ESSENTIAL (1-2) -> PAUSE (2 only: the
ledger). Each level also scales the research CPU quota (1, 0.5, 0.25, 0).

Rules
* escalation is immediate (one bad sample is enough);
* hysteresis: a metric that crossed a threshold stays "on" until it is back past its exit value (threshold x exit
  ratio), so a value hovering at the threshold does not toggle;
* recovery is slow and stepwise: one level down at a time, only after `cooldown_s` at the current level AND
  `recover_samples` consecutive samples that ask for less;
* flapping: more than `flap_max` level changes within `flap_window_s` holds the level for `flap_hold_s`
  (recorded as `flapping`);
* fail safe: a required metric that is missing, or a telemetry source older than `stale_s`, means PAUSE. Unknown
  is never healthy.
"""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any

# ---- workloads and profiles ----------------------------------------------------------------------------------------
WORKLOADS: dict[str, int] = {"capture": 1, "gaps": 2, "outcomes": 3, "smart_money": 4, "early": 5, "alpha_v2": 6,
                             "backtest": 7}
# The workload that consumes each research stream (the worker skips a stream whose workload is not allowed, and the
# guard counts only those streams as backlog: a shed stream is bounded by the relay's MAXLEN and lost entries are
# ledgered as gaps, so its age must not hold research in a level that is what stops it being drained).
STREAM_WORKLOAD: dict[str, str] = {"capture": "capture", "tap": "early", "trades": "smart_money"}
# retention / daily maintenance frees space: allowed down to ESSENTIAL, never while paused
MAINTENANCE = "maintenance"

PROFILES = ("off", "minimal", "balanced", "balanced_v2", "extended")
PROFILE_MAX_PRIORITY = {"off": 0, "minimal": 3, "balanced": 5, "balanced_v2": 6, "extended": 7}
# Workloads a profile never runs although their priority is within its maximum. balanced_v2 is BALANCED plus a bounded
# Alpha V2 shadow evaluation, without backtests (docs/intelligence/V1_V2_PAPER_SHADOW.md).
PROFILE_EXCLUDED: dict[str, frozenset[str]] = {"balanced_v2": frozenset({"backtest"})}
# Profiles whose Alpha V2 runs with some inputs known to be missing: the worker says so at start, and reports label it.
PARTIAL_PROFILES: dict[str, str] = {
    "balanced_v2": "partial V2: Smart Money V2 only sees the data the research stack receives (no RPC sync; V1 "
                   "tracker trades only once INTEL_TRADES_HANDOVER_ENABLED is released in production); dimensions "
                   "without data are reported unavailable, never filled in",
}

# Settings a profile imposes on the research worker (research stack only). Flags not listed stay off. Budgets are
# the static research allocations in docs/intelligence/PROVIDER_BUDGETS.md; resource limits come from the
# resources.PROFILES entry named in "intel_worker_profile".
PROFILE_SETTINGS: dict[str, dict[str, Any]] = {
    "off": {
        "intel_capture_enabled": False, "intel_discovery_enabled": False, "intel_outcomes_enabled": False,
        "intel_sm_enabled": False, "intel_sm_sync_enabled": False, "intel_early_enabled": False,
        "intel_alpha_v2_enabled": False, "intel_quotes_enabled": False, "intel_shadow_enabled": False,
        "intel_worker_profile": "lean",
    },
    "minimal": {
        "intel_capture_enabled": True, "intel_outcomes_enabled": True,
        "intel_discovery_enabled": False, "intel_early_enabled": False, "intel_sm_enabled": False,
        "intel_sm_sync_enabled": False, "intel_alpha_v2_enabled": False, "intel_quotes_enabled": False,
        "intel_shadow_enabled": False,
        "intel_worker_profile": "lean",
        "intel_capture_max_per_cycle": 300, "intel_negative_sample_rate": 0.05,
        "intel_outcome_requests_per_minute": 20, "intel_outcome_max_tokens": 200,
        "intel_retention_days": 7, "intel_retention_signal_days": 120,
    },
    "balanced": {
        "intel_capture_enabled": True, "intel_outcomes_enabled": True, "intel_sm_enabled": True,
        "intel_discovery_enabled": True, "intel_early_enabled": True,
        "intel_sm_sync_enabled": False, "intel_alpha_v2_enabled": False, "intel_quotes_enabled": False,
        "intel_shadow_enabled": False,
        "intel_worker_profile": "balanced",
        "intel_capture_max_per_cycle": 300, "intel_outcome_requests_per_minute": 20,
        "intel_outcome_max_tokens": 300, "intel_tick_max_per_minute": 300, "intel_tick_retention_hours": 6,
        "intel_tick_bar_retention_days": 7, "intel_early_tokens_per_pass": 100,
        "intel_retention_days": 5, "intel_retention_signal_days": 120, "intel_sm_retention_days": 60,
        "intel_discovery_rpc_per_minute": 5,
    },
    # BALANCED + a bounded Alpha V2 shadow evaluation (V1 vs V2 paper experiment). To stay below the 70 % SHED storage
    # line in the same 5 GB budget, snapshots and tick bars are kept 3 days instead of 5 / 7, Alpha V2 evaluates 15
    # tokens per 5-minute pass, samples 5 % of non-candidates and keeps unlinked evaluations 3 days. The guard sheds
    # Alpha V2 first (priority 6). Quotes stay off (execution is an estimate, labelled as such).
    "balanced_v2": {
        "intel_capture_enabled": True, "intel_outcomes_enabled": True, "intel_sm_enabled": True,
        "intel_discovery_enabled": True, "intel_early_enabled": True, "intel_alpha_v2_enabled": True,
        "intel_sm_sync_enabled": False, "intel_quotes_enabled": False, "intel_shadow_enabled": False,
        "intel_worker_profile": "balanced",
        "intel_capture_max_per_cycle": 300, "intel_outcome_requests_per_minute": 20,
        "intel_outcome_max_tokens": 300, "intel_tick_max_per_minute": 300, "intel_tick_retention_hours": 6,
        "intel_tick_bar_retention_days": 3, "intel_early_tokens_per_pass": 100,
        "intel_alpha_v2_tokens_per_pass": 15, "intel_alpha_v2_sample_rate": 0.05, "intel_alpha_v2_retention_days": 3,
        "intel_alpha_v2_position_sol": 0.25,
        "intel_retention_days": 3, "intel_retention_signal_days": 120, "intel_sm_retention_days": 60,
        "intel_discovery_rpc_per_minute": 5,
    },
    "extended": {
        "intel_capture_enabled": True, "intel_outcomes_enabled": True, "intel_sm_enabled": True,
        "intel_discovery_enabled": True, "intel_early_enabled": True, "intel_alpha_v2_enabled": True,
        "intel_sm_sync_enabled": False, "intel_quotes_enabled": False, "intel_shadow_enabled": False,
        "intel_worker_profile": "balanced",
        "intel_capture_max_per_cycle": 300, "intel_outcome_requests_per_minute": 20,
        "intel_outcome_max_tokens": 300, "intel_tick_max_per_minute": 300, "intel_tick_retention_hours": 6,
        "intel_tick_bar_retention_days": 7, "intel_early_tokens_per_pass": 100,
        "intel_alpha_v2_tokens_per_pass": 30, "intel_alpha_v2_sample_rate": 0.1, "intel_alpha_v2_retention_days": 7,
        "intel_retention_days": 5, "intel_retention_signal_days": 120, "intel_sm_retention_days": 60,
        "intel_discovery_rpc_per_minute": 5,
    },
}

LEVELS = ("NORMAL", "SHED", "ESSENTIAL", "PAUSE")
LEVEL_MAX_PRIORITY = {0: 7, 1: 3, 2: 2, 3: 0}
LEVEL_CPU_SCALE = {0: 1.0, 1: 0.5, 2: 0.25, 3: 0.0}


def check_profile(name: str | None) -> str:
    p = str(name or "off").strip().lower()
    if p not in PROFILES:
        raise ValueError(f"unknown INTEL_RESEARCH_PROFILE {name!r} (known: {', '.join(PROFILES)})")
    return p


def profile_settings(name: str | None) -> dict[str, Any]:
    return dict(PROFILE_SETTINGS[check_profile(name)])


def allowed(workload: str, profile: str, level: int) -> bool:
    """May `workload` run under `profile` at guard `level`?"""
    profile = check_profile(profile)
    if profile == "off":
        return False
    if workload == MAINTENANCE:
        return level <= 2
    pr = WORKLOADS[workload]
    if pr > PROFILE_MAX_PRIORITY[profile] or workload in PROFILE_EXCLUDED.get(profile, ()):
        return False
    if level >= 3:
        return workload == "gaps"
    return pr <= LEVEL_MAX_PRIORITY[level]


def allowed_set(profile: str, level: int) -> list[str]:
    return [w for w in [*WORKLOADS, MAINTENANCE] if allowed(w, profile, level)]


# ---- metric rules ---------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Rule:
    """Severity 1 / 2 / 3 (SHED / ESSENTIAL / PAUSE) when the value crosses shed / essential / pause.
    lower_is_worse: the value must stay ABOVE the thresholds. A threshold of None skips that severity.
    required: missing means PAUSE (fail safe). source: the telemetry source whose age is checked."""
    shed: float | None
    essential: float | None
    pause: float | None
    lower_is_worse: bool = False
    required: bool = False
    source: str = "host"
    exit_ratio: float = 0.8
    note: str = ""


DEFAULT_RULES: dict[str, Rule] = {
    # host pressure (PSI, %, avg10) and capacity: /proc on the shared kernel
    "psi_cpu_some_avg10": Rule(40.0, 60.0, 80.0, required=True, note="tasks waiting for a CPU"),
    "psi_mem_some_avg10": Rule(5.0, 10.0, 20.0, required=True, note="tasks stalled on memory (reclaim, swap-in)"),
    "psi_mem_full_avg10": Rule(1.0, 3.0, 5.0, required=True, note="all tasks stalled on memory"),
    "psi_io_some_avg10": Rule(20.0, 35.0, 50.0, required=True, note="tasks waiting for IO"),
    "psi_io_full_avg10": Rule(5.0, 10.0, 20.0, required=True),
    "mem_available_mb": Rule(1500.0, 1000.0, 700.0, lower_is_worse=True, required=True),
    "disk_free_gb": Rule(12.0, 8.0, 5.0, lower_is_worse=True, required=True),
    # production, from the host telemetry exporter (deploy/research/prod_telemetry.py): read-only probes
    "prod_pg_latency_ms": Rule(20.0, 50.0, 100.0, required=True, source="prod"),
    "prod_redis_latency_ms": Rule(5.0, 20.0, 50.0, required=True, source="prod"),
    "prod_api_latency_ms": Rule(250.0, 500.0, 1000.0, required=True, source="prod"),
    "prod_scanner_cycle_ratio": Rule(1.10, 1.25, 1.50, required=True, source="prod",
                                     note="scanner cycle p95 over the last 15 min / its 24 h baseline"),
    "prod_heartbeat_age_s": Rule(120.0, 240.0, 360.0, required=True, source="prod",
                                 note="age of the oldest live-engine heartbeat (enabled accounts; beats every 60 s)"),
    "prod_scanner_overdue_s": Rule(120.0, 240.0, 360.0, required=True, source="prod",
                                   note="seconds since the last finished scanner cycle beyond its 24 h p95 gap"),
    "prod_restarts_delta": Rule(None, None, 0.5, required=True, source="prod",
                                note="production container restarts since the last sample"),
    "prod_oom_delta": Rule(None, None, 0.5, required=True, source="prod",
                           note="production OOM kills since the last sample"),
    "research_restarts_delta": Rule(0.5, None, None, source="prod", note="research container restarts"),
    "research_oom_delta": Rule(None, 0.5, None, source="prod", note="research OOM kills"),
    # research itself
    "research_storage_share": Rule(0.70, 0.85, 0.95, required=True, source="research",
                                   note="research PostgreSQL + logs over the 5 GB budget"),
    "research_queue_depth": Rule(500.0, 1000.0, 1500.0, source="research"),
    "research_queue_oldest_s": Rule(120.0, 300.0, 600.0, source="research"),
    "provider_quota_share": Rule(0.80, 0.95, 1.0, source="research",
                                 note="highest provider use over its research allocation, last minute"),
}


def _over(rule: Rule, v: float, t: float) -> bool:
    return v < t if rule.lower_is_worse else v > t


def _cleared(rule: Rule, v: float, t: float) -> bool:
    """Past the exit value (hysteresis) in the healthy direction."""
    if rule.lower_is_worse:
        return v >= t / rule.exit_ratio
    return v <= t * rule.exit_ratio


# ---- the state machine ----------------------------------------------------------------------------------------------
@dataclass
class GuardConfig:
    cooldown_s: float = 300.0          # minimum time at a level before stepping down
    recover_samples: int = 4           # consecutive calmer samples before stepping down
    flap_window_s: float = 3600.0
    flap_max: int = 6                  # level changes per window before the hold
    flap_hold_s: float = 1800.0
    stale_s: float = 120.0             # a telemetry source older than this is stale -> PAUSE


@dataclass
class Guard:
    profile: str = "off"
    rules: dict[str, Rule] = field(default_factory=lambda: dict(DEFAULT_RULES))
    cfg: GuardConfig = field(default_factory=GuardConfig)
    level: int = 3                     # start paused: research earns its way up (stepwise, with cooldowns)
    since: float | None = None
    calm: int = 0
    active: dict[str, int] = field(default_factory=dict)        # metric -> severity currently latched
    changes: deque = field(default_factory=lambda: deque(maxlen=64))
    hold_until: float = 0.0
    transitions: int = 0

    def __post_init__(self) -> None:
        self.profile = check_profile(self.profile)

    def severity(self, name: str, v: float) -> int:
        rule = self.rules[name]
        cur = self.active.get(name, 0)
        sev = 0
        for k, t in ((1, rule.shed), (2, rule.essential), (3, rule.pause)):
            if t is None:
                continue
            if _over(rule, v, t) or (k <= cur and not _cleared(rule, v, t)):
                sev = k
        if sev:
            self.active[name] = sev
        else:
            self.active.pop(name, None)
        return sev

    def step(self, metrics: dict[str, float | None], now: float,
             ages: dict[str, float | None] | None = None) -> dict[str, Any]:
        """One sample. `ages`: telemetry source -> age in seconds (None = never seen)."""
        ages = ages or {}
        reasons: list[str] = []
        stale: list[str] = []
        target = 0
        sources = {r.source for r in self.rules.values() if r.required}
        for src in sorted(sources):
            a = ages.get(src, 0.0) if src in ages or src == "host" else None
            if a is None or a > self.cfg.stale_s:
                stale.append(f"{src} telemetry {'missing' if a is None else f'{a:.0f}s old'}")
        for name, rule in self.rules.items():
            v = metrics.get(name)
            if v is None:
                if rule.required:
                    stale.append(f"{name} unknown")
                continue
            sev = self.severity(name, float(v))
            if sev:
                reasons.append(f"{name}={v} ({LEVELS[sev]})")
                target = max(target, sev)
        if stale:
            target = 3
            reasons = [*stale, *reasons]
        prev = self.level
        if self.since is None:
            self.since = now
        flapping = now < self.hold_until
        if target > self.level:
            self._move(target, now)
        elif target < self.level:
            self.calm += 1
            wait = self.cfg.flap_hold_s if flapping else self.cfg.cooldown_s
            if now - self.since >= wait and self.calm >= self.cfg.recover_samples:
                self._move(self.level - 1, now)
        else:
            self.calm = 0
        recent = [t for t in self.changes if now - t <= self.cfg.flap_window_s]
        if len(recent) > self.cfg.flap_max and not flapping:
            self.hold_until = now + self.cfg.flap_hold_s
            self.changes.clear()          # the hold settles these changes; recovery afterwards is counted afresh
            flapping = True
        if self.profile == "off":
            return self._decision(prev, now, target, ["profile OFF"], stale, flapping, off=True)
        return self._decision(prev, now, target, reasons, stale, flapping)

    def _move(self, level: int, now: float) -> None:
        self.level = level
        self.since = now
        self.calm = 0
        self.transitions += 1
        self.changes.append(now)

    def _decision(self, prev: int, now: float, target: int, reasons: list[str], stale: list[str], flapping: bool,
                  off: bool = False) -> dict[str, Any]:
        lvl = 3 if off else self.level
        return {"profile": self.profile, "level": LEVELS[lvl], "level_n": lvl, "target": LEVELS[target],
                "changed": prev != self.level, "from": LEVELS[prev], "since": self.since, "at": now,
                "allowed": [] if off else allowed_set(self.profile, lvl),
                "cpu_scale": 0.0 if off else LEVEL_CPU_SCALE[lvl], "reasons": reasons, "stale": stale,
                "flapping": flapping, "hold_until": self.hold_until if flapping else None,
                "transitions": self.transitions,
                "scope": "research only: never pauses scanning, the API, paper or live trading"}


def decision_fresh(decision: dict[str, Any] | None, now: float, max_age_s: float) -> bool:
    return bool(decision) and isinstance(decision.get("at"), (int, float)) and now - float(decision["at"]) <= max_age_s


def worker_view(decision: dict[str, Any] | None, now: float, max_age_s: float) -> dict[str, Any]:
    """What the research worker does with the published decision: a missing, unreadable or stale decision is
    PAUSE (fail safe), never NORMAL."""
    if not decision_fresh(decision, now, max_age_s):
        why = "no guard decision" if not decision else f"guard decision stale (> {max_age_s:.0f}s)"
        return {"level": "PAUSE", "level_n": 3, "allowed": ["gaps"], "cpu_scale": 0.0, "reasons": [why],
                "fail_safe": True}
    d = dict(decision or {})
    d["fail_safe"] = False
    return d


def rules_table() -> list[dict[str, Any]]:
    return [{"metric": k, **asdict(r)} for k, r in DEFAULT_RULES.items()]
