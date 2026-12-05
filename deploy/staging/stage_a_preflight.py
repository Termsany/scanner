#!/usr/bin/env python3
"""Stage A preflight: checks a RENDERED staging compose file before anything is started.

    docker compose -p alpha-staging -f docker-compose.yml -f docker-compose.staging.yml \
        --env-file .env.staging config > /tmp/staged.yml
    python3 deploy/staging/stage_a_preflight.py /tmp/staged.yml            # Stage A (every research flag off)
    python3 deploy/staging/stage_a_preflight.py /tmp/staged.yml --stage B  # Stage B (flags may be on)

It reads only the file it is given. It starts, stops and connects to nothing, and it never prints a secret's value,
only its name. Exit 0: every check passed (warnings are printed). Exit 1: at least one check failed.
`docker compose config` inlines the env_file values, so secrets set in backend/.env.staging are checked too.
"""

from __future__ import annotations

import argparse
import re
import sys
from urllib.parse import urlparse

import yaml

PROJECT = "alpha-staging"
APP_SERVICES = ("api", "worker", "intel-worker")
# must be empty in every staging service: real-money keys, the wallet encryption keys, anything that reaches users
FORBIDDEN = ("LIVE_PRIVATE_KEY", "ETH_PRIVATE_KEY", "LIVE_KEY_ENCRYPTION_KEY", "LIVE_KEY_ENCRYPTION_KEYS",
             "TELEGRAM_BOT_TOKEN", "RESEND_API_KEY")
SECRET_RE = re.compile(r"(PRIVATE_KEY|MNEMONIC|SEED_PHRASE|ENCRYPTION_KEY)", re.I)
# provider keys are allowed but shared with production (same quota): warn so the owner decides
SHARED_QUOTA = ("JUPITER_API_KEY", "PUMPPORTAL_API_KEY", "BIRDEYE_API_KEY", "ANTHROPIC_API_KEY", "LLM_API_KEY",
                "GOPLUS_ACCESS_TOKEN", "RUGCHECK_API_KEY")
# Redis ACL users (deploy/redis/start.sh): each client service signs in as its own user with its own secret
REDIS_USERS = {"api": "api", "worker": "worker", "intel-worker": "intel"}
STAGING_SECRETS_DIR = "secrets-staging"
# host ports already bound on the production host (the compose defaults and the ports the inspection found)
PRODUCTION_PORTS = {8000, 3000, 5432, 6379, 80, 443, 22, 8300, 3300, 3100, 3200, 4430, 8069, 8100, 8180, 34400}


def _env(svc: dict) -> dict[str, str]:
    env = svc.get("environment") or {}
    if isinstance(env, list):
        env = dict(e.split("=", 1) if "=" in e else (e, "") for e in env)
    return {k: "" if v is None else str(v) for k, v in env.items()}


def _mem_mb(v) -> float:
    if v is None:
        return float("inf")
    if isinstance(v, (int, float)):
        return float(v) / 2**20
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([kmg]?)b?", str(v).strip().lower())
    if not m:
        return float("inf")
    n, u = float(m.group(1)), m.group(2)
    return n / 1024 if u == "k" else n if u == "m" else n * 1024 if u == "g" else n / 2**20


def check(c: dict, stage: str) -> tuple[list[str], list[str]]:
    fail: list[str] = []
    warn: list[str] = []
    s = c.get("services") or {}

    if c.get("name") != PROJECT:
        fail.append(f"compose project is {c.get('name')!r}, not {PROJECT!r} (would share production containers)")
    for need in ("postgres", "redis", *APP_SERVICES):
        if need not in s:
            fail.append(f"service {need} missing")

    for name, svc in s.items():
        env = _env(svc)
        for k, v in env.items():
            if v.lstrip().startswith("#"):
                fail.append(f"{name}: {k} holds a comment as its value (no comment after an empty KEY= in env files)")
            if v and (k in FORBIDDEN or SECRET_RE.search(k)):
                fail.append(f"{name}: {k} is set (must be empty in staging)")
            if v and k in SHARED_QUOTA:
                warn.append(f"{name}: {k} is set: staging shares that provider quota with production")
        if svc.get("privileged"):
            fail.append(f"{name}: privileged container")
        if str(svc.get("network_mode", "")).startswith(("host", "container:", "service:")):
            fail.append(f"{name}: network_mode {svc['network_mode']} (leaves the staging network)")
        for p in svc.get("ports") or []:
            ip = p.get("host_ip") if isinstance(p, dict) else None
            pub = int(p.get("published", 0) or 0) if isinstance(p, dict) else 0
            if ip != "127.0.0.1":
                fail.append(f"{name}: port {p} is not bound to 127.0.0.1")
            if pub in PRODUCTION_PORTS:
                fail.append(f"{name}: host port {pub} is a production port")
        for vol in svc.get("volumes") or []:
            if isinstance(vol, dict) and vol.get("type") == "bind":
                src, ro = str(vol.get("source", "")), bool(vol.get("read_only"))
                if not ro:
                    fail.append(f"{name}: writable host bind {src}")
                if src.startswith(("/var/lib/docker", "/var/run/docker.sock", "/opt", "/srv", "/etc")) \
                        and "backend/data" not in src:
                    fail.append(f"{name}: binds host path {src}")

    for name in APP_SERVICES:
        env = _env(s.get(name) or {})
        for key, host in (("DATABASE_URL", "postgres"), ("INTEL_DATABASE_URL", "postgres"), ("REDIS_URL", "redis")):
            if env.get(key):
                h = urlparse(env[key].replace("+asyncpg", "")).hostname
                if h is None:
                    fail.append(f"{name}: {key} is not a URL (an env-file comment read as the value?)")
                elif h != host:
                    fail.append(f"{name}: {key} points at {h!r}, not the staging {host!r} service")
        if name in ("api", "worker"):
            mode = env.get("LIVE_MODE", "")
            if mode not in ("off", "dry"):
                fail.append(f"{name}: LIVE_MODE={mode!r} (staging allows off or dry)")
            elif mode == "dry" and stage == "A":
                warn.append(f"{name}: LIVE_MODE=dry: quotes Jupiter on the shared quota; Stage A expects off")
            if env.get("ETH_TRADER_MODE", "off") != "off":
                fail.append(f"{name}: ETH_TRADER_MODE={env['ETH_TRADER_MODE']!r}")
        if stage == "A":
            on = sorted(k for k, v in env.items()
                        if re.fullmatch(r"INTEL_[A-Z0-9_]*ENABLED", k) and k != "INTEL_HEALTH_GATES_ENABLED"
                        and v.strip().lower() in ("1", "true", "yes", "on"))
            if on:
                fail.append(f"{name}: research flags on in Stage A: {', '.join(on)}")

    iw = s.get("intel-worker") or {}
    if _env(iw).get("INTEL_WORKER_PROFILE") != "balanced":
        fail.append(f"intel-worker: profile {_env(iw).get('INTEL_WORKER_PROFILE')!r}, staging uses 'balanced'")
    try:
        if float(iw.get("cpus", 99)) > 0.5:
            fail.append(f"intel-worker: cpus {iw.get('cpus')} > 0.5")
    except (TypeError, ValueError):
        fail.append("intel-worker: no CPU quota")
    if _mem_mb(iw.get("mem_limit")) > 768:
        fail.append(f"intel-worker: mem_limit {iw.get('mem_limit')} > 768m")
    if not iw.get("read_only"):
        fail.append("intel-worker: filesystem not read-only")

    fail += _redis_acl_checks(c)

    for vname, v in (c.get("volumes") or {}).items():
        real = (v or {}).get("name", vname)
        if (v or {}).get("external"):
            fail.append(f"volume {vname}: external (could be production's)")
        elif not str(real).startswith(f"{PROJECT}_"):
            fail.append(f"volume {vname}: named {real!r}, not scoped to {PROJECT}")
    for nname, n in (c.get("networks") or {}).items():
        if (n or {}).get("external"):
            fail.append(f"network {nname}: external (could join production's)")
    return fail, warn


def _nets(svc: dict) -> set[str]:
    n = svc.get("networks") or {}
    return set(n) if isinstance(n, (dict, list)) else set()


def _redis_acl_checks(c: dict) -> list[str]:
    """Redis isolation and ACL sign-in, as in production, with staging's own passwords."""
    fail: list[str] = []
    s = c.get("services") or {}
    redis = s.get("redis") or {}
    if "/opt/redis/start.sh" not in " ".join(map(str, redis.get("entrypoint") or [])):
        fail.append("redis: not started by deploy/redis/start.sh (no ACL users)")
    if redis.get("ports"):
        fail.append("redis: publishes a port")
    if _nets(redis) != {"data"}:
        fail.append(f"redis: networks {sorted(_nets(redis))}, must be only the internal data network")
    if not ((c.get("networks") or {}).get("data") or {}).get("internal"):
        fail.append("network data: not internal (Redis and PostgreSQL would have a route out)")
    if "data" in _nets(s.get("dashboard") or {}):
        fail.append("dashboard: on the data network (must not reach Redis or PostgreSQL)")
    if _nets(s.get("intel-worker") or {}) != {"data", "edge"}:
        fail.append(f"intel-worker: networks {sorted(_nets(s.get('intel-worker') or {}))}, expected data and edge")
    for name, user in REDIS_USERS.items():
        svc = s.get(name) or {}
        env = _env(svc)
        if env.get("REDIS_USERNAME") != user:
            fail.append(f"{name}: REDIS_USERNAME={env.get('REDIS_USERNAME')!r}, expected {user!r}")
        if env.get("REDIS_PASSWORD_FILE") != "/run/secrets/redis_password":
            fail.append(f"{name}: REDIS_PASSWORD_FILE is not /run/secrets/redis_password")
        if env.get("REDIS_PASSWORD"):
            fail.append(f"{name}: REDIS_PASSWORD is set (passwords only as secret files)")
        if urlparse(env.get("REDIS_URL", "")).password:
            fail.append(f"{name}: REDIS_URL carries a password")
        sec = [(x.get("source"), x.get("target")) if isinstance(x, dict) else (x, x) for x in svc.get("secrets") or []]
        if sec != [(f"redis_{user}", "redis_password")]:
            fail.append(f"{name}: secrets {sec}, expected only redis_{user} as redis_password")
    for sname, sec in (c.get("secrets") or {}).items():
        path = str((sec or {}).get("file", "")).replace("\\", "/")
        if sname.startswith("redis_") and f"/{STAGING_SECRETS_DIR}/" not in f"/{path}":
            fail.append(f"secret {sname}: file {path} is not under ./{STAGING_SECRETS_DIR} (production's passwords?)")
    return fail


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("rendered", help="output of `docker compose ... config`")
    ap.add_argument("--stage", choices=("A", "B"), default="A")
    a = ap.parse_args()
    with open(a.rendered, encoding="utf-8") as f:
        c = yaml.safe_load(f)
    fail, warn = check(c, a.stage)
    for w in warn:
        print(f"WARN  {w}")
    for x in fail:
        print(f"FAIL  {x}")
    print(f"Stage {a.stage} preflight: {'FAIL' if fail else 'OK'} ({len(fail)} failed, {len(warn)} warnings)")
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
