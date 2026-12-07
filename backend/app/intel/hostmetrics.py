"""Host telemetry for the research guard, read without privileges (no Docker socket, no capabilities).

Inside a container on cgroup v2, /proc/pressure/* and /proc/meminfo describe the whole host (they are not
namespaced), and statvfs on any path of the Docker data disk gives that disk's free space. Every reader returns
None for what it cannot read: the guard turns unknown into PAUSE, never into healthy.

Production telemetry comes from a file written by the host exporter (deploy/research/prod_telemetry.py, a
production-side proposal) and bind-mounted read-only into the guard: {"at": epoch, "metrics": {...}}.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from typing import Any


def parse_psi(text: str) -> dict[str, float]:
    """'some avg10=1.23 avg60=... total=...' / 'full ...' -> {'some_avg10': 1.23, 'some_avg60': ..., ...}."""
    out: dict[str, float] = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] not in ("some", "full"):
            continue
        for kv in parts[1:]:
            k, _, v = kv.partition("=")
            if k in ("avg10", "avg60", "avg300"):
                try:
                    out[f"{parts[0]}_{k}"] = float(v)
                except ValueError:
                    pass
            elif k == "total":
                try:
                    out[f"{parts[0]}_total_us"] = float(v)
                except ValueError:
                    pass
    return out


def parse_meminfo(text: str) -> dict[str, float]:
    """kB values -> MB."""
    out: dict[str, float] = {}
    for line in text.splitlines():
        k, _, rest = line.partition(":")
        bits = rest.split()
        if bits:
            try:
                out[k.strip()] = float(bits[0]) / 1024.0
            except ValueError:
                pass
    return out


def parse_kv(text: str) -> dict[str, float]:
    """cgroup 'key value' files (memory.events, memory.stat)."""
    out: dict[str, float] = {}
    for line in text.splitlines():
        bits = line.split()
        if len(bits) == 2:
            try:
                out[bits[0]] = float(bits[1])
            except ValueError:
                pass
    return out


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="ascii", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def host_metrics(proc: str = "/proc", disk_path: str = "/", cgroup: str = "/sys/fs/cgroup") -> dict[str, float | None]:
    m: dict[str, float | None] = {}
    for res in ("cpu", "memory", "io"):
        t = _read(os.path.join(proc, "pressure", res))
        p = parse_psi(t) if t else {}
        short = "mem" if res == "memory" else res
        m[f"psi_{short}_some_avg10"] = p.get("some_avg10")
        # cpu "full" exists on newer kernels only and is not meaningful at the system level
        m[f"psi_{short}_full_avg10"] = p.get("full_avg10") if res != "cpu" else None
    mi = _read(os.path.join(proc, "meminfo"))
    mem = parse_meminfo(mi) if mi else {}
    m["mem_available_mb"] = round(mem["MemAvailable"], 1) if "MemAvailable" in mem else None
    m["mem_total_mb"] = round(mem["MemTotal"], 1) if "MemTotal" in mem else None
    if "SwapTotal" in mem and "SwapFree" in mem:
        m["swap_used_mb"] = round(mem["SwapTotal"] - mem["SwapFree"], 1)
    try:
        du = shutil.disk_usage(disk_path)          # statvfs on POSIX: space available to unprivileged users
        m["disk_free_gb"] = round(du.free / 1e9, 2)
        m["disk_total_gb"] = round(du.total / 1e9, 2)
    except OSError:
        m["disk_free_gb"] = None
    ev = _read(os.path.join(cgroup, "memory.events"))
    if ev:
        m["own_oom_kill"] = parse_kv(ev).get("oom_kill")
    la = _read(os.path.join(proc, "loadavg"))
    if la:
        try:
            m["load1"] = float(la.split()[0])
        except (ValueError, IndexError):
            pass
    return m


def read_prod_telemetry(path: str, now: float | None = None) -> tuple[dict[str, float | None], float | None]:
    """(metrics, age_s). A missing or unreadable file is ({}, None): stale, so the guard pauses research."""
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
        at = float(doc["at"])
        metrics = doc.get("metrics") or {}
        if not isinstance(metrics, dict):
            return {}, None
    except (OSError, ValueError, KeyError, TypeError):
        return {}, None
    clean: dict[str, float | None] = {}
    for k, v in metrics.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            clean[str(k)] = None
        else:
            clean[str(k)] = float(v)
    return clean, max(0.0, (now or time.time()) - at)


class Deltas:
    """Counters (restarts, OOM kills) -> increase since the previous sample. The first sample is a baseline (0)."""

    def __init__(self) -> None:
        self.prev: dict[str, float] = {}

    def __call__(self, name: str, value: float | None) -> float | None:
        if value is None:
            return None
        p = self.prev.get(name)
        self.prev[name] = value
        if p is None or value < p:          # first sample, or the counter was reset
            return 0.0
        return value - p


# The scanner's last-finish age is judged against its own p95 gap between finished cycles (the 24 h before), held
# inside these bounds so a scanner that slowly degrades cannot widen the allowance past 4 min, and a missing
# baseline is the strict end.
SCANNER_GAP_BASELINE_S = (60.0, 240.0)


def scanner_overdue(last_finish_age_s: float | None, gap_p95_s: float | None) -> float | None:
    """Seconds the scanner is past its normal gap between finished cycles (0 while within it); None when unknown."""
    if last_finish_age_s is None:
        return None
    lo, hi = SCANNER_GAP_BASELINE_S
    base = lo if gap_p95_s is None else min(max(gap_p95_s, lo), hi)
    return round(max(0.0, last_finish_age_s - base), 1)


def derive_prod(raw: dict[str, Any], deltas: Deltas) -> dict[str, float | None]:
    """Exporter counters -> the guard's prod_* metrics.

    prod_heartbeat_age_s is the oldest live-engine heartbeat over the enabled trading accounts (engines beat every
    60 s); with no enabled account it is the scanner's overdue time, so it is never left empty. An exporter older
    than telemetry_version 2 sent the scanner's last-finish age under prod_heartbeat_age_s: it is used as before
    for both metrics until the exporter is updated (rollout order does not matter)."""
    out = {k: raw.get(k) for k in ("prod_pg_latency_ms", "prod_redis_latency_ms", "prod_api_latency_ms",
                                   "prod_scanner_cycle_ratio")}
    if raw.get("telemetry_version") is None:                     # exporter v1
        out["prod_heartbeat_age_s"] = raw.get("prod_heartbeat_age_s")
        out["prod_scanner_overdue_s"] = scanner_overdue(raw.get("prod_heartbeat_age_s"), None)
    else:
        out["prod_scanner_overdue_s"] = scanner_overdue(raw.get("prod_scanner_last_finish_age_s"),
                                                        raw.get("prod_scanner_gap_p95_s"))
        engines = raw.get("prod_engines")
        out["prod_heartbeat_age_s"] = (out["prod_scanner_overdue_s"] if engines == 0
                                       else raw.get("prod_engine_heartbeat_age_s"))
    out["prod_restarts_delta"] = deltas("prod_restarts", raw.get("prod_restarts_total"))
    out["prod_oom_delta"] = deltas("prod_oom", raw.get("prod_oom_total"))
    out["research_restarts_delta"] = deltas("research_restarts", raw.get("research_restarts_total"))
    out["research_oom_delta"] = deltas("research_oom", raw.get("research_oom_total"))
    return out
