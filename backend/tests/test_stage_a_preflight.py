"""deploy/staging/stage_a_preflight.py: the Stage A invariants on a rendered staging compose file (the shape
`docker compose config` prints). CI also runs the script on the real rendered file (job staging-config)."""

import copy
import importlib.util
from pathlib import Path

import pytest

_P = Path(__file__).resolve().parents[2] / "deploy" / "staging" / "stage_a_preflight.py"
_spec = importlib.util.spec_from_file_location("stage_a_preflight", _P)
pf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pf)

FLAGS = {k: "false" for k in ("INTEL_CAPTURE_ENABLED", "INTEL_OUTCOMES_ENABLED", "INTEL_SHADOW_ENABLED",
                               "INTEL_SM_ENABLED", "INTEL_DISCOVERY_ENABLED", "INTEL_EARLY_ENABLED",
                               "INTEL_ALPHA_V2_ENABLED", "INTEL_QUOTES_ENABLED")}
DB = "postgresql+asyncpg://alpha:pw@postgres:5432/alpha"


def _redis(user):      # the Redis ACL sign-in of one client service (docs/security/REDIS_ACL.md)
    return {"REDIS_USERNAME": user, "REDIS_PASSWORD_FILE": "/run/secrets/redis_password"}


def _secret(user):
    return [{"source": f"redis_{user}", "target": "redis_password"}]
GOOD = {
    "name": "alpha-staging",
    "services": {
        "postgres": {"image": "postgres:16-alpine", "volumes": [{"type": "volume", "source": "pgdata",
                                                                 "target": "/var/lib/postgresql/data"}]},
        "redis": {"image": "redis:7-alpine", "entrypoint": ["/bin/sh", "/opt/redis/start.sh"],
                  "networks": {"data": None}},
        "api": {"environment": {"DATABASE_URL": DB, "REDIS_URL": "redis://redis:6379/0", "LIVE_MODE": "off",
                                "ETH_TRADER_MODE": "off", "LIVE_PRIVATE_KEY": "", "ETH_PRIVATE_KEY": "",
                                "TELEGRAM_BOT_TOKEN": "", **FLAGS, **_redis("api")},
                "secrets": _secret("api"), "networks": {"data": None, "edge": None},
                "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 8000, "published": "18000"}],
                "volumes": [{"type": "bind", "source": "/home/x/scanner/backend/data", "target": "/srv/data",
                             "read_only": True}]},
        "worker": {"environment": {"DATABASE_URL": DB, "REDIS_URL": "redis://redis:6379/0", "LIVE_MODE": "off",
                                   "ETH_TRADER_MODE": "off", "LIVE_PRIVATE_KEY": "", **FLAGS, **_redis("worker")},
                   "secrets": _secret("worker"), "networks": {"data": None, "edge": None}},
        "intel-worker": {"environment": {"DATABASE_URL": DB, "REDIS_URL": "redis://redis:6379/0",
                                         "INTEL_WORKER_PROFILE": "balanced", "INTEL_HEALTH_GATES_ENABLED": "true",
                                         **FLAGS, **_redis("intel")},
                         "secrets": _secret("intel"), "networks": {"data": None, "edge": None},
                         "cpus": 0.5, "mem_limit": "805306368", "read_only": True},
        "dashboard": {"ports": [{"host_ip": "127.0.0.1", "target": 3000, "published": "13000"}],
                      "networks": {"edge": None}},
    },
    "volumes": {"pgdata": {"name": "alpha-staging_pgdata"}},
    "networks": {"data": {"name": "alpha-staging_data", "internal": True}, "edge": {"name": "alpha-staging_edge"}},
    "secrets": {f"redis_{u}": {"file": f"/home/x/scanner/secrets-staging/redis_{u}.pw"}
                for u in ("api", "worker", "intel", "health")},
}


def run(c, stage="A"):
    return pf.check(c, stage)


def test_the_staging_layout_passes():
    fail, warn = run(GOOD)
    assert fail == [] and warn == []


def mutate(path, value):
    c = copy.deepcopy(GOOD)
    node = c
    for k in path[:-1]:
        node = node[k]
    if value is KeyError:
        node.pop(path[-1])
    else:
        node[path[-1]] = value
    return c


@pytest.mark.parametrize("path,value,needle", [
    (("name",), "alpha-scanner", "compose project"),
    (("services", "api", "environment", "LIVE_MODE"), "live", "LIVE_MODE='live'"),
    (("services", "worker", "environment", "ETH_TRADER_MODE"), "live", "ETH_TRADER_MODE"),
    (("services", "api", "environment", "LIVE_PRIVATE_KEY"), "5xSecret", "LIVE_PRIVATE_KEY is set"),
    (("services", "worker", "environment", "LIVE_KEY_ENCRYPTION_KEY"), "k", "LIVE_KEY_ENCRYPTION_KEY is set"),
    (("services", "api", "environment", "TELEGRAM_BOT_TOKEN"), "123:abc", "TELEGRAM_BOT_TOKEN is set"),
    (("services", "api", "environment", "SOME_WALLET_MNEMONIC"), "words", "SOME_WALLET_MNEMONIC is set"),
    (("services", "intel-worker", "environment", "INTEL_ALPHA_V2_ENABLED"), "true", "research flags on"),
    (("services", "worker", "environment", "INTEL_CAPTURE_ENABLED"), "1", "research flags on"),
    (("services", "api", "environment", "DATABASE_URL"), "postgresql+asyncpg://alpha:pw@10.0.0.5:5432/alpha",
     "not the staging 'postgres'"),
    (("services", "intel-worker", "environment", "REDIS_URL"), "redis://prod-redis:6379/0", "not the staging 'redis'"),
    (("services", "intel-worker", "environment", "DATABASE_URL"), "# postgresql+asyncpg://x@postgres/alpha",
     "is not a URL"),
    (("services", "intel-worker", "environment", "INTEL_WORKER_CPU_AFFINITY"), "# optional, e.g. 1",
     "comment as its value"),
    (("services", "api", "ports"), [{"host_ip": "0.0.0.0", "target": 8000, "published": "18000"}], "not bound"),
    (("services", "api", "ports"), [{"host_ip": "127.0.0.1", "target": 8000, "published": "8000"}], "production port"),
    (("services", "api", "ports"), [{"host_ip": "127.0.0.1", "target": 8000, "published": "8300"}], "production port"),
    (("services", "dashboard", "ports"), [{"host_ip": "127.0.0.1", "target": 3000, "published": "3300"}],
     "production port"),
    (("services", "intel-worker", "cpus"), 2.0, "cpus"),
    (("services", "intel-worker", "mem_limit"), "2g", "mem_limit"),
    (("services", "intel-worker", "read_only"), False, "read-only"),
    (("services", "intel-worker", "environment", "INTEL_WORKER_PROFILE"), "full", "profile"),
    (("volumes", "pgdata"), {"name": "alpha-scanner_pgdata", "external": True}, "external"),
    (("volumes", "pgdata"), {"name": "alpha-scanner_pgdata"}, "not scoped"),
    (("services", "redis"), KeyError, "service redis missing"),
])
def test_each_violation_fails_with_its_reason(path, value, needle):
    fail, _ = run(mutate(path, value))
    assert any(needle in f for f in fail), fail


def test_host_network_privileged_and_writable_binds_fail():
    c = copy.deepcopy(GOOD)
    c["services"]["worker"]["network_mode"] = "host"
    c["services"]["worker"]["privileged"] = True
    c["services"]["api"]["volumes"][0]["read_only"] = False
    fail, _ = run(c)
    assert any("network_mode" in f for f in fail) and any("privileged" in f for f in fail)
    assert any("writable host bind" in f for f in fail)


def test_stage_b_allows_research_flags_but_never_keys_or_live():
    c = mutate(("services", "intel-worker", "environment", "INTEL_CAPTURE_ENABLED"), "true")
    assert run(c, "B")[0] == []
    c["services"]["api"]["environment"]["LIVE_MODE"] = "live"
    assert run(c, "B")[0]


def test_shared_provider_keys_and_dry_mode_are_warnings_only():
    c = mutate(("services", "worker", "environment", "BIRDEYE_API_KEY"), "k")
    c["services"]["api"]["environment"]["LIVE_MODE"] = "dry"
    fail, warn = run(c)
    assert fail == [] and any("BIRDEYE_API_KEY" in w for w in warn) and any("dry" in w for w in warn)


def test_no_secret_value_is_ever_printed(capsys, tmp_path):
    import sys

    import yaml

    c = mutate(("services", "api", "environment", "LIVE_PRIVATE_KEY"), "5xVERYSECRETVALUE")
    p = tmp_path / "staged.yml"
    p.write_text(yaml.safe_dump(c))
    argv = sys.argv
    sys.argv = ["x", str(p)]
    try:
        assert pf.main() == 1
    finally:
        sys.argv = argv
    out = capsys.readouterr().out
    assert "LIVE_PRIVATE_KEY" in out and "5xVERYSECRETVALUE" not in out


@pytest.mark.parametrize("path,value,needle", [
    (("services", "redis", "entrypoint"), KeyError, "no ACL users"),
    (("services", "redis", "ports"), [{"host_ip": "127.0.0.1", "target": 6379, "published": "16379"}],
     "publishes a port"),
    (("services", "redis", "networks"), {"data": None, "edge": None}, "only the internal data network"),
    (("networks", "data", "internal"), False, "not internal"),
    (("services", "dashboard", "networks"), {"edge": None, "data": None}, "dashboard: on the data network"),
    (("services", "intel-worker", "networks"), {"edge": None}, "expected data and edge"),
    (("services", "intel-worker", "environment", "REDIS_USERNAME"), "worker", "expected 'intel'"),
    (("services", "intel-worker", "environment", "REDIS_USERNAME"), KeyError, "expected 'intel'"),
    (("services", "api", "environment", "REDIS_PASSWORD_FILE"), KeyError, "REDIS_PASSWORD_FILE"),
    (("services", "worker", "environment", "REDIS_PASSWORD"), "pw", "REDIS_PASSWORD is set"),
    (("services", "api", "environment", "REDIS_URL"), "redis://api:pw@redis:6379/0", "carries a password"),
    (("services", "intel-worker", "secrets"), [{"source": "redis_worker", "target": "redis_password"}],
     "expected only redis_intel"),
    (("services", "api", "secrets"), KeyError, "expected only redis_api"),
    (("secrets", "redis_intel", "file"), "/home/x/scanner/secrets/redis_intel.pw", "production's passwords"),
])
def test_redis_acl_violations_fail(path, value, needle):
    fail, _ = run(mutate(path, value))
    assert any(needle in f for f in fail), fail
