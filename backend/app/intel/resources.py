"""Resource profiles for the research worker (Phase 9). Only the research worker process applies them; the scanner,
the API and the live trader never import this module's `apply`.

A profile bounds what research may take from a shared host:

* cpu_quota        share of one core the worker process may use, enforced in-process (CpuBudget below) so it also
                   works without container limits; 0 = unbounded. Docker's `cpus:` is the outer limit.
* nice             OS scheduling priority (POSIX). The kernel runs the scanner first whenever both want a core.
* cpu_affinity     optional core list ("2,3"). Validated against the cores this process may actually use
                   (os.sched_getaffinity); an invalid or unsupported request is refused and reported, never guessed.
* mem_soft_mb      above this RSS the worker skips engine passes (recorded), so it does not grow into the hard
                   container limit (mem_limit in compose).
* max_db_sessions, db_pool_size, batch_rows, offload_workers
                   database connection, batch and concurrency limits (existing INTEL_* settings).

Backpressure is unchanged: the bounded streams drop and count above INTEL_BUS_MAX_BACKLOG, so a slower worker shows
up as backlog and counted drops, never as an unbounded queue or a silent loss.
"""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class Profile:
    name: str
    cpu_quota: float          # cores; 0 = unbounded
    nice: int
    max_db_sessions: int
    db_pool_size: int
    batch_rows: int
    offload_workers: int
    mem_soft_mb: int
    note: str


PROFILES: dict[str, Profile] = {
    "full": Profile("full", 0.0, 0, 2, 2, 250, 1, 640, "Phase 7 behaviour: no in-process CPU bound, normal priority"),
    "balanced": Profile("balanced", 0.5, 10, 2, 2, 250, 1, 512,
                        "experimental: half a core, lower OS priority"),
    "lean": Profile("lean", 0.25, 19, 1, 1, 100, 1, 384,
                    "experimental: a quarter core, lowest priority, one DB session, small batches"),
}


def resolve(settings: Any) -> Profile:
    """The profile named by INTEL_WORKER_PROFILE, with explicit INTEL_WORKER_CPU_QUOTA / INTEL_WORKER_NICE overrides."""
    name = str(getattr(settings, "intel_worker_profile", "full") or "full")
    if name not in PROFILES:
        raise ValueError(f"unknown INTEL_WORKER_PROFILE {name!r} (known: {', '.join(PROFILES)})")
    p = PROFILES[name]
    q = getattr(settings, "intel_worker_cpu_quota", None)
    n = getattr(settings, "intel_worker_nice", None)
    if q is not None or n is not None:
        p = Profile(**{**asdict(p), "cpu_quota": float(q) if q is not None else p.cpu_quota,
                       "nice": int(n) if n is not None else p.nice, "name": f"{p.name}+override"})
    if not 0 <= p.cpu_quota <= 64 or not 0 <= p.nice <= 19:
        raise ValueError("cpu_quota must be within 0..64 cores and nice within 0..19")
    return p


def parse_affinity(spec: str | None, available: set[int] | None) -> tuple[set[int] | None, str]:
    """('2,3' or '2-3') -> the requested cores if every one is usable here; otherwise (None, reason)."""
    if not spec or not str(spec).strip():
        return None, "not requested"
    if available is None:
        return None, "refused: CPU affinity is not supported on this platform"
    want: set[int] = set()
    try:
        for part in str(spec).split(","):
            part = part.strip()
            if "-" in part:
                a, b = (int(x) for x in part.split("-", 1))
                if b < a:
                    raise ValueError
                want |= set(range(a, b + 1))
            elif part:
                want.add(int(part))
    except ValueError:
        return None, f"refused: cannot parse {spec!r}"
    missing = sorted(want - available)
    if not want or missing:
        return None, f"refused: cores {missing or spec} are not available to this process (has {sorted(available)})"
    if want == available:
        return None, "ignored: the request equals every core this process already has"
    return want, "applied"


class CpuBudget:
    """Keeps the process's CPU time at or below `quota` cores over a sliding window by sleeping (cooperatively) when
    it is ahead. CPU is process time (all threads); time is monotonic. Every throttle is counted."""

    def __init__(self, quota: float, window_s: float = 1.0, *, cpu=time.process_time, clock=time.monotonic) -> None:
        self.quota = float(quota)
        self.window_s = window_s
        self._cpu, self._clock = cpu, clock
        self._c0, self._t0 = cpu(), clock()
        self.throttled_s = 0.0
        self.throttles = 0

    def owed(self) -> float:
        """Seconds to sleep now so that cpu / wall <= quota over the current window."""
        if self.quota <= 0:
            return 0.0
        c, t = self._cpu() - self._c0, self._clock() - self._t0
        need = c / self.quota - t
        if t >= self.window_s and need <= 0:          # new window
            self._c0, self._t0 = self._cpu(), self._clock()
        return max(0.0, need)

    async def wait(self) -> None:
        s = self.owed()
        if s > 0.0005:
            self.throttles += 1
            self.throttled_s += s
            await asyncio.sleep(min(s, 5.0))

    def snapshot(self) -> dict[str, Any]:
        return {"quota": self.quota, "throttles": self.throttles, "throttled_s": round(self.throttled_s, 3)}


_BUDGET: CpuBudget | None = None


def budget() -> CpuBudget | None:
    return _BUDGET


def rss_mb() -> float | None:
    try:
        with open("/proc/self/statm", encoding="ascii") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1048576
    except Exception:
        try:
            import resource

            return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
        except Exception:
            return None


def apply(settings: Any) -> tuple[Any, dict[str, Any]]:
    """Apply a profile to THIS process (the research worker): returns (settings with the profile's limits, report).
    Nothing here can raise the process's priority or widen its limits."""
    global _BUDGET
    p = resolve(settings)
    report: dict[str, Any] = {"profile": p.name, "note": p.note, "cpu_quota": p.cpu_quota}
    try:
        cur = os.nice(0)
        if p.nice > cur:
            os.nice(p.nice - cur)
        report["nice"] = os.nice(0)
    except (AttributeError, OSError) as e:
        report["nice"] = f"unsupported ({type(e).__name__})"
    avail = set(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None
    want, why = parse_affinity(getattr(settings, "intel_worker_cpu_affinity", ""), avail)
    if want is not None:
        try:
            os.sched_setaffinity(0, want)
            report["cpu_affinity"] = sorted(want)
        except OSError as e:
            why = f"refused by the OS ({e})"
    report["cpu_affinity_status"] = why
    report["host_cpus"] = os.cpu_count()
    report["usable_cpus"] = sorted(avail) if avail is not None else None
    _BUDGET = CpuBudget(p.cpu_quota) if p.cpu_quota > 0 else None
    upd = {"intel_max_db_sessions": min(int(getattr(settings, "intel_max_db_sessions", 2)), p.max_db_sessions),
           "intel_db_pool_size": min(int(getattr(settings, "intel_db_pool_size", 2)), p.db_pool_size),
           "intel_batch_rows": min(int(getattr(settings, "intel_batch_rows", 250)), p.batch_rows),
           "intel_offload_workers": min(int(getattr(settings, "intel_offload_workers", 1)), p.offload_workers),
           "intel_worker_mem_soft_mb": p.mem_soft_mb}
    report["limits"] = upd
    return settings.model_copy(update=upd), report
