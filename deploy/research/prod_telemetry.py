#!/usr/bin/env python3
"""Production telemetry for the research guard. PRODUCTION-SIDE PROPOSAL: installed only at Stage B with the
owner's approval (SINGLE_VPS_DEPLOYMENT_RUNBOOK.md). Runs on the HOST from a systemd timer, outside Docker, as
root (like deploy/monitor/watchdog.py), standard library only.

Read-only probes, no change to production:
* PostgreSQL round trip (`select 1`, timed by psql itself inside the container) and the scanner's cycle times from
  `scanner_runs` (p95 of the last 15 min over the p95 of the 24 h before), plus the age of the last finished cycle
  and the p95 of the gaps between finished cycles over the 24 h before the last 15 min (the guard compares the two:
  `prod_scanner_overdue_s`);
* the live engines' heartbeats: `tracker_cursors` `live:heartbeat:<account>` for every enabled trading account
  (each engine writes it every 60 s); the age of the oldest, or null when an enabled account has none;
* Redis round trip (PING as the `health` ACL user, which may run nothing else);
* API latency (GET /healthz on the loopback port, median of 3);
* restart counts (docker inspect) and OOM kills (each container's cgroup memory.events) for production and research.

It writes one JSON file atomically: /var/lib/sirb-research/telemetry/prod.json = {"at": epoch, "metrics": {...}}.
The research guard reads it through a read-only bind mount. A probe that fails leaves its metric null; the guard
treats null and a file older than 120 s as stale and pauses research (fail safe). Research containers get no Docker
socket and no production credential from this: the file holds numbers only.
"""

from __future__ import annotations

import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request

APP = os.environ.get("ALPHA_DIR", "/opt/alpha-scanner")
PROD_PROJECT = os.environ.get("PROD_PROJECT", "alpha-scanner")
RESEARCH_PROJECT = os.environ.get("RESEARCH_PROJECT", "sirb-research")
OUT = os.environ.get("RESEARCH_TELEMETRY_FILE", "/var/lib/sirb-research/telemetry/prod.json")
API = os.environ.get("PROD_API_HEALTH", "")   # empty: found from the api container's published port (docker port)
TIMEOUT = 20


def run(args: list[str], timeout: int = TIMEOUT) -> str:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=True).stdout


def container(project: str, service: str) -> str | None:
    out = run(["docker", "ps", "-q", "--filter", f"label=com.docker.compose.project={project}",
               "--filter", f"label=com.docker.compose.service={service}"]).split()
    return out[0] if out else None


def psql(cid: str, *commands: str) -> str:
    args = ["docker", "exec", cid, "psql", "-U", "alpha", "-d", "alpha", "-tA", "-X"]
    for c in commands:
        args += ["-c", c]
    return run(args)


def pg_metrics(m: dict) -> None:
    cid = container(PROD_PROJECT, "postgres")
    if not cid:
        return
    out = psql(cid, "\\timing on", "select 1")
    t = re.findall(r"Time:\s*([\d.]+)\s*ms", out)
    if t:
        m["prod_pg_latency_ms"] = float(t[-1])
    # scanner_runs gets its row when a cycle FINISHES; gaps between finishes are 60 s at p50 and ~180 s at p95 on a
    # healthy day, so the last-finish age is judged against that baseline by the guard, never against a fixed 120 s
    q = ("with r as (select started_at, finished_at, "
         "  extract(epoch from finished_at - lag(finished_at) over (order by finished_at)) as gap "
         "  from scanner_runs where started_at >= now() - interval '24 hours 15 minutes' and finished_at is not null) "
         "select "
         "percentile_cont(0.95) within group (order by extract(epoch from finished_at - started_at)) "
         "  filter (where started_at >= now() - interval '15 minutes'), "
         "percentile_cont(0.95) within group (order by extract(epoch from finished_at - started_at)) "
         "  filter (where started_at < now() - interval '15 minutes'), "
         "extract(epoch from now() - max(finished_at)), "
         "percentile_cont(0.95) within group (order by gap) "
         "  filter (where gap is not null and finished_at < now() - interval '15 minutes') "
         "from r")
    row = [x for x in psql(cid, q).strip().split("|")]
    if len(row) == 4:
        recent, base, age, gap = (float(x) if x else None for x in row)
        if recent is not None and base:
            m["prod_scanner_cycle_ratio"] = round(recent / base, 3)
        if age is not None:
            m["prod_scanner_last_finish_age_s"] = round(age, 1)
        if gap is not None:
            m["prod_scanner_gap_p95_s"] = round(gap, 1)


def engine_metrics(m: dict) -> None:
    """Oldest live-engine heartbeat over the ENABLED trading accounts (a retired account's key is left behind and
    ignored). An enabled account without a readable heartbeat makes the age unknown (null: the guard pauses)."""
    cid = container(PROD_PROJECT, "postgres")
    if not cid:
        return
    q = ("select count(*), count(c.value), "
         "extract(epoch from now() - min(c.value::timestamptz)) "
         "from trading_accounts a left join tracker_cursors c on c.key = 'live:heartbeat:' || a.name "
         "where a.enabled")
    row = psql(cid, q).strip().split("|")
    if len(row) != 3:
        return
    n, known, age = int(row[0]), int(row[1]), (float(row[2]) if row[2] else None)
    m["prod_engines"] = n
    m["prod_engine_heartbeat_age_s"] = round(age, 1) if n and known == n and age is not None else None


def redis_metrics(m: dict) -> None:
    cid = container(PROD_PROJECT, "redis")
    if not cid:
        return
    # PING round trips for ~2 s as the `health` ACL user (it may only PING); redis-cli prints min / max / avg
    p = subprocess.run(["docker", "exec", cid, "sh", "-c",
                        'REDISCLI_AUTH="$(cat /run/secrets/redis_health)" timeout -s INT 2 '
                        "redis-cli --no-auth-warning --user health --latency --raw 2>&1 || true"],
                       capture_output=True, text=True, timeout=TIMEOUT)
    nums = re.findall(r"avg[:=\s]+([\d.]+)", p.stdout)
    if nums:
        m["prod_redis_latency_ms"] = float(nums[-1])
    else:
        bits = p.stdout.split()
        if len(bits) >= 3:          # --raw: "min max avg samples"
            try:
                m["prod_redis_latency_ms"] = float(bits[2])
            except ValueError:
                pass


def api_url() -> str:
    """PROD_API_HEALTH, or the loopback address production publishes its api on (API_BIND differs per host, so it
    is read from Docker, not assumed): `docker port <api> 8000/tcp` -> 127.0.0.1:NNNN."""
    if API:
        return API
    ids = run(["docker", "ps", "-q", "--filter", f"label=com.docker.compose.project={PROD_PROJECT}",
               "--filter", "label=com.docker.compose.service=api"]).split()
    if not ids:
        raise RuntimeError("no running production api container")
    bind = run(["docker", "port", ids[0], "8000/tcp"]).split()[0]
    return f"http://{bind}/healthz"


def api_metrics(m: dict) -> None:
    url = api_url()
    ts = []
    for _ in range(3):
        t = time.perf_counter()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "sirb-research-telemetry"}),
                                        timeout=5) as r:
                r.read()
                if r.status != 200:
                    return
        except Exception:
            return
        ts.append((time.perf_counter() - t) * 1000)
    m["prod_api_latency_ms"] = round(statistics.median(ts), 1)


def oom_kills(cid: str) -> int | None:
    """oom_kill count of one running container, or None when its cgroup was not found (unknown, never 0).
    systemd nests a dashed slice name: sirb-research.slice lives under sirb.slice."""
    for path in (f"/sys/fs/cgroup/system.slice/docker-{cid}.scope/memory.events",
                 f"/sys/fs/cgroup/sirb.slice/sirb-research.slice/docker-{cid}.scope/memory.events"):
        try:
            for line in open(path, encoding="ascii"):
                k, v = line.split()
                if k == "oom_kill":
                    return int(v)
        except OSError:
            continue
    return None


def restart_metrics(m: dict) -> None:
    for project, key in ((PROD_PROJECT, "prod"), (RESEARCH_PROJECT, "research")):
        ids = run(["docker", "ps", "-aq", "--no-trunc", "--filter", f"label=com.docker.compose.project={project}"]).split()
        restarts = 0
        if ids:            # one inspect call for all containers (each docker call costs the host CPU)
            for line in run(["docker", "inspect", "-f", "{{.RestartCount}}", *ids]).split():
                restarts += int(line or 0)
        m[f"{key}_restarts_total"] = restarts
        # OOM kills: running containers only (an exited one, research-init, has no cgroup left). One unknown
        # container makes the total unknown (null), which the guard treats as stale, never as "no OOM".
        running = run(["docker", "ps", "-q", "--no-trunc", "--filter", f"label=com.docker.compose.project={project}"]).split()
        counts = [oom_kills(cid) for cid in running]
        m[f"{key}_oom_total"] = None if any(c is None for c in counts) else sum(counts)


def write(doc: dict) -> None:
    d = os.path.dirname(OUT)
    os.makedirs(d, mode=0o755, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".prod-", dir=d)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(doc, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, OUT)


def main() -> int:
    m: dict = {"telemetry_version": 2}     # 2: engine heartbeats + scanner gap baseline (app.intel.hostmetrics)
    errors = {}
    for name, fn in (("pg", pg_metrics), ("engines", engine_metrics), ("redis", redis_metrics), ("api", api_metrics),
                     ("restarts", restart_metrics)):
        try:
            fn(m)
        except Exception as e:  # noqa: BLE001 - a failed probe leaves its metrics null (the guard pauses)
            errors[name] = type(e).__name__
    write({"at": time.time(), "metrics": m, "errors": errors, "source": "deploy/research/prod_telemetry.py"})
    return 0


if __name__ == "__main__":
    sys.exit(main())
