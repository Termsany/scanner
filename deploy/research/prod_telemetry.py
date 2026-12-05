#!/usr/bin/env python3
"""Production telemetry for the research guard. PRODUCTION-SIDE PROPOSAL: installed only at Stage B with the
owner's approval (SINGLE_VPS_DEPLOYMENT_RUNBOOK.md). Runs on the HOST from a systemd timer, outside Docker, as
root (like deploy/monitor/watchdog.py), standard library only.

Read-only probes, no change to production:
* PostgreSQL round trip (`select 1`, timed by psql itself inside the container) and the scanner's cycle times from
  `scanner_runs` (p95 of the last 15 min over the p95 of the 24 h before), plus the age of the last finished cycle;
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
    q = ("select "
         "percentile_cont(0.95) within group (order by extract(epoch from finished_at - started_at)) "
         "  filter (where started_at >= now() - interval '15 minutes'), "
         "percentile_cont(0.95) within group (order by extract(epoch from finished_at - started_at)) "
         "  filter (where started_at < now() - interval '15 minutes'), "
         "extract(epoch from now() - max(finished_at)) "
         "from scanner_runs where started_at >= now() - interval '24 hours 15 minutes' and finished_at is not null")
    row = [x for x in psql(cid, q).strip().split("|")]
    if len(row) == 3:
        recent, base, age = (float(x) if x else None for x in row)
        if recent is not None and base:
            m["prod_scanner_cycle_ratio"] = round(recent / base, 3)
        if age is not None:
            m["prod_heartbeat_age_s"] = round(age, 1)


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
    m: dict = {}
    errors = {}
    for name, fn in (("pg", pg_metrics), ("redis", redis_metrics), ("api", api_metrics),
                     ("restarts", restart_metrics)):
        try:
            fn(m)
        except Exception as e:  # noqa: BLE001 - a failed probe leaves its metrics null (the guard pauses)
            errors[name] = type(e).__name__
    write({"at": time.time(), "metrics": m, "errors": errors, "source": "deploy/research/prod_telemetry.py"})
    return 0


if __name__ == "__main__":
    sys.exit(main())
