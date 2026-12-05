#!/usr/bin/env python3
"""Single-VPS research stack preflight: checks the research compose file before anything is started.

    docker compose -p sirb-research -f docker-compose.research.yml --env-file .env.research config > /tmp/research.yml
    python3 deploy/research/research_preflight.py /tmp/research.yml
    python3 deploy/research/research_preflight.py /tmp/research.yml --handoff    # with docker-compose.research.handoff.yml

Without docker (unit tests, a laptop): `--raw docker-compose.research.yml --env-file .env.research.example` renders the
file itself (variables and YAML merge keys only).

Isolation invariants (SINGLE_VPS_ARCHITECTURE.md): its own project name, no published port, no Docker socket, no
privileged or host namespaces, no capability beyond the database / Redis entrypoints' ownership fix, read-only roots,
CPU and memory limits on every service with no swap, totals within the research budget, only research secrets
and volumes, no trading or production credential in any environment, the research profile OFF unless asked for,
the guard required. It reads only the file it is given and never prints a secret's value. Exit 1 on any failure.
"""

from __future__ import annotations

import argparse
import os
import re
import sys

import yaml

PROJECT = "sirb-research"
LONG_RUNNING = ("research-postgres", "research-redis", "research-guard", "intel-worker")
PY_SERVICES = ("research-init", "research-guard", "intel-worker", "research-relay")
CAPS_ALLOWED = {"research-postgres": {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"},
                "research-redis": {"CHOWN", "DAC_OVERRIDE", "SETGID", "SETUID"}}
BIND_ALLOWED = ("deploy/research/redis_start.sh", "/telemetry")
SECRET_DIR = "secrets-research"
# per-container caps may add up to this; the systemd slice (0.75 vCPU, 1280 MB) bounds the running total
MAX_CPUS_SUM = 1.4
MAX_MEM_SUM_MB = 1400
WORKER_MEM_MB = (512, 768)
FORBIDDEN_ENV = re.compile(r"(PRIVATE_KEY|ENCRYPTION_KEY|MNEMONIC|SEED_PHRASE|SECRET|TELEGRAM_BOT_TOKEN|RESEND_API_KEY|"
                           r"JUPITER_API_KEY|PUMPPORTAL_API_KEY|BIRDEYE_API_KEY|LIVE_RPC_URL|ETH_RPC_URL|HELIUS|"
                           r"ANTHROPIC_API_KEY|LLM_API_KEY|NOWPAYMENTS|STRIPE|LIVE_MODE|ETH_TRADER_MODE)", re.I)
PROFILES = ("off", "minimal", "balanced", "balanced_v2", "extended")


def mb(v) -> float | None:
    if v is None:
        return None
    s = str(v).strip().lower()
    m = re.fullmatch(r"([\d.]+)\s*([kmg]?)b?", s)
    if not m:
        return None
    n = float(m.group(1))
    return {"": n / 1048576, "k": n / 1024, "m": n, "g": n * 1024}[m.group(2)]


def _env(svc: dict) -> dict:
    e = svc.get("environment") or {}
    if isinstance(e, list):
        e = dict(x.split("=", 1) if "=" in x else (x, "") for x in e)
    return {str(k): ("" if v is None else str(v)) for k, v in e.items()}


def _vol(v) -> tuple[str, str, str, bool]:
    """(type, source, target, read_only) for short or long volume syntax."""
    if isinstance(v, dict):
        return v.get("type", "volume"), str(v.get("source", "")), str(v.get("target", "")), bool(v.get("read_only"))
    parts = str(v).split(":")
    src, tgt = parts[0], parts[1] if len(parts) > 1 else ""
    ro = len(parts) > 2 and "ro" in parts[2].split(",")
    typ = "bind" if src.startswith((".", "/", "$")) else "volume"
    return typ, src, tgt, ro


def check(c: dict, handoff: bool = False) -> tuple[list[str], list[str]]:
    fail: list[str] = []
    warn: list[str] = []
    if c.get("name") != PROJECT:
        fail.append(f"project name must be {PROJECT} (got {c.get('name')!r})")
    services = c.get("services") or {}
    for need in (*LONG_RUNNING, "research-init"):
        if need not in services:
            fail.append(f"service {need} missing")
    if "research-relay" in services and not handoff:
        fail.append("research-relay present without --handoff (the hand-over is Stage D, owner approval)")
    nets = c.get("networks") or {}
    data = nets.get("research-data") or {}
    if not data.get("internal"):
        fail.append("network research-data must be internal")
    for n, spec in nets.items():
        if (spec or {}).get("external") and not (handoff and n == "prod-data"):
            fail.append(f"external network {n} (only prod-data, only with --handoff)")
    for n, spec in (c.get("secrets") or {}).items():
        f = str((spec or {}).get("file", ""))
        if SECRET_DIR not in f.replace("\\", "/"):
            fail.append(f"secret {n} is not under ./{SECRET_DIR} ({f})")
    for n in (c.get("volumes") or {}):
        if not str(n).startswith("research-"):
            fail.append(f"named volume {n} is not a research volume")
    cpus_sum = mem_sum = 0.0
    for name, s in services.items():
        if s.get("ports"):
            fail.append(f"{name} publishes a port")
        if s.get("privileged"):
            fail.append(f"{name} is privileged")
        for k in ("network_mode", "pid", "ipc", "userns_mode"):
            if str(s.get(k, "")).startswith("host"):
                fail.append(f"{name} uses the host {k}")
        if s.get("devices"):
            fail.append(f"{name} maps devices")
        caps = set(s.get("cap_add") or [])
        if caps - CAPS_ALLOWED.get(name, set()):
            fail.append(f"{name} adds capabilities {sorted(caps - CAPS_ALLOWED.get(name, set()))}")
        if "ALL" not in [str(x).upper() for x in (s.get("cap_drop") or [])]:
            fail.append(f"{name} does not drop all capabilities")
        if not any("no-new-privileges" in str(x) for x in (s.get("security_opt") or [])):
            fail.append(f"{name} lacks no-new-privileges")
        if s.get("read_only") is not True:
            fail.append(f"{name} root filesystem is writable")
        for v in s.get("volumes") or []:
            typ, src, tgt, ro = _vol(v)
            if "docker.sock" in src or "docker.sock" in tgt or src.startswith("/var/run") or src == "/":
                fail.append(f"{name} mounts {src} (Docker socket or host root)")
            elif typ == "bind":
                if not ro:
                    fail.append(f"{name} bind mount {src} is not read-only")
                if not any(a in src.replace("\\", "/") or a == tgt for a in BIND_ALLOWED):
                    fail.append(f"{name} binds an unexpected host path {src}")
            elif typ == "volume" and not str(src).startswith("research-") and src:
                fail.append(f"{name} uses volume {src}")
        cpus = s.get("cpus")
        mem = mb(s.get("mem_limit"))
        if cpus in (None, "", 0, "0"):
            fail.append(f"{name} has no CPU limit")
        else:
            cpus_sum += float(cpus) if name != "research-init" else 0.0
        if mem is None:
            fail.append(f"{name} has no memory limit")
        else:
            mem_sum += mem if name != "research-init" else 0.0
            if mb(s.get("memswap_limit")) != mem:
                fail.append(f"{name} may swap (memswap_limit != mem_limit)")
        if not s.get("pids_limit"):
            fail.append(f"{name} has no pids limit")
        if name in LONG_RUNNING and not s.get("healthcheck"):
            fail.append(f"{name} has no health check")
        if name in LONG_RUNNING and "research-relay" != name:
            lg = s.get("logging") or {}
            if not (lg.get("options") or {}).get("max-size"):
                fail.append(f"{name} logs are unbounded (logging max-size)")
        nets_s = s.get("networks") or []
        nets_s = list(nets_s) if not isinstance(nets_s, dict) else list(nets_s)
        if name in ("research-postgres", "research-redis", "research-guard") and nets_s != ["research-data"]:
            fail.append(f"{name} must be on research-data only (got {nets_s})")
        if "prod-data" in nets_s and name != "research-relay":
            fail.append(f"{name} joins production's network")
        env = _env(s)
        for k, v in env.items():
            if FORBIDDEN_ENV.search(k) and v:
                fail.append(f"{name} environment carries {k}")
        if name in PY_SERVICES:
            if "DATABASE_URL" in env and "research-postgres" not in env["DATABASE_URL"] and name != "research-relay":
                fail.append(f"{name} DATABASE_URL does not point at research-postgres")
            if "REDIS_URL" in env and "research-redis" not in env["REDIS_URL"]:
                fail.append(f"{name} REDIS_URL does not point at research-redis")
            if not env.get("REDIS_USERNAME"):
                fail.append(f"{name} has no Redis ACL user")
        if name == "intel-worker":
            prof = env.get("INTEL_RESEARCH_PROFILE", "")
            if prof not in PROFILES:
                fail.append(f"intel-worker INTEL_RESEARCH_PROFILE {prof!r} unknown")
            elif prof != "off":
                warn.append(f"research profile is {prof!r} (default off): needs the owner's stage approval")
            try:
                if float(env.get("INTEL_GUARD_COOLDOWN_S", "300")) < 120:
                    warn.append("guard cooldown below 120 s (CI drills only; the VPS keeps the 300 s default)")
            except ValueError:
                fail.append("INTEL_GUARD_COOLDOWN_S is not a number")
            if env.get("INTEL_GUARD_REQUIRED", "").lower() != "true":
                fail.append("intel-worker must run with INTEL_GUARD_REQUIRED=true")
            if mem is not None and not WORKER_MEM_MB[0] <= mem <= WORKER_MEM_MB[1]:
                fail.append(f"intel-worker memory {mem:.0f} MB outside {WORKER_MEM_MB}")
            if cpus not in (None, "") and float(cpus) > 0.5:
                fail.append(f"intel-worker CPU {cpus} > 0.5")
        if name == "research-relay":
            src = env.get("RELAY_SOURCE_REDIS_URL", "")
            if "redis://redis:" not in src:
                warn.append(f"relay source {src!r} is not production's compose service name")
    if cpus_sum > MAX_CPUS_SUM:
        fail.append(f"CPU limits add up to {cpus_sum:.2f} > {MAX_CPUS_SUM}")
    if mem_sum > MAX_MEM_SUM_MB:
        fail.append(f"memory limits add up to {mem_sum:.0f} MB > {MAX_MEM_SUM_MB}")
    return fail, warn


_VAR = re.compile(r"\$\{([A-Z0-9_]+)(?:(:?[-?])([^}]*))?\}")


def render(path: str, env: dict[str, str]) -> dict:
    """Minimal `docker compose config`: ${VAR}, ${VAR:-default}, ${VAR:?error}, $$ -> $, then YAML (merge keys)."""
    text = open(path, encoding="utf-8").read()

    def sub(m: re.Match) -> str:
        k, op, arg = m.group(1), m.group(2), m.group(3)
        v = env.get(k)
        if op in (":-", "-"):
            return v if v not in (None, "") or (op == "-" and v is not None) else (arg or "")
        if op in (":?", "?"):
            if v in (None, ""):
                raise SystemExit(f"required variable {k} is not set")
            return v
        return v or ""
    text = _VAR.sub(sub, text).replace("$$", "$")
    return yaml.safe_load(text)


def env_file(path: str) -> dict[str, str]:
    out = {}
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.split(" #")[0].strip()
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("file", nargs="?")
    ap.add_argument("--raw", nargs="*", help="compose files to render without docker (later ones merged shallowly)")
    ap.add_argument("--env-file")
    ap.add_argument("--handoff", action="store_true")
    a = ap.parse_args()
    if a.raw:
        env = {**os.environ, **(env_file(a.env_file) if a.env_file else {})}
        c: dict = {}
        for f in a.raw:
            part = render(f, env)
            for k, v in part.items():
                if isinstance(v, dict) and isinstance(c.get(k), dict):
                    for sk, sv in v.items():
                        c[k][sk] = {**c[k][sk], **sv} if isinstance(sv, dict) and isinstance(c[k].get(sk), dict) else sv
                else:
                    c[k] = v
    else:
        c = yaml.safe_load(open(a.file, encoding="utf-8"))
    fail, warn = check(c, handoff=a.handoff)
    for w in warn:
        print(f"WARN  {w}")
    for f in fail:
        print(f"FAIL  {f}")
    print("OK" if not fail else f"{len(fail)} failure(s)")
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
