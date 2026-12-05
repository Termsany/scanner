"""The research clients under the Redis ACLs (docs/security/REDIS_ACL.md, "Research worker").

The research worker signs in as its own least-privilege user `intel`: the research bus (sirb:intel:*) and the
provider call budgets only, never the security cache, the sign-in counters, signals, live prices or the trading
data. The scanner (user `worker`) may write the research bus. Both fail closed on unusable credentials. The live
checks against a real Redis are deploy/redis/acl_smoke.sh and deploy/redis/intel_bus_smoke.sh (CI compose-smoke).
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

from app.config import RedisCredentialsError, Settings

ROOT = Path(__file__).resolve().parents[2]


def _acl_users() -> dict[str, list[str]]:
    text = (ROOT / "deploy/redis/start.sh").read_text(encoding="utf-8").replace("\\\n", " ")
    cmd = next(line for line in text.splitlines() if "redis-server" in line and "--user" in line)
    return {c.replace('"', " ").split()[0]: c.replace('"', " ").split()[1:] for c in cmd.split("--user ")[1:]}


def _start_var(name: str) -> list[str]:
    line = next(x for x in (ROOT / "deploy/redis/start.sh").read_text(encoding="utf-8").splitlines()
                if x.startswith(name + "="))
    return line.split("=", 1)[1].strip('"').split()


@pytest.fixture(scope="module")
def compose():
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))


# ---- the ACL ---------------------------------------------------------------------------------------------------
def test_intel_user_gets_only_the_research_keys_and_no_channel():
    rules = _acl_users()["intel"]
    keys = {r for r in rules if r.startswith(("~", "%"))}
    assert keys == {"~sirb:intel:*", "~intel:budget:*", "~gecko:calls:*", "~gecko:blocked"}
    assert not any(r.startswith("&") for r in rules), "the research worker has no pub/sub channel"
    assert "resetkeys" in rules and "resetchannels" in rules and "$INTEL_CMDS" in rules
    for forbidden in ("sec:", "sig:", "rl:", "livepx:", "chart:", "ai:", "gecko:api", "alpha:signals"):
        assert not any(forbidden in r for r in rules), forbidden


def test_intel_commands_exclude_pubsub_key_listing_dangerous_and_admin():
    cmds = _start_var("INTEL_CMDS")
    assert cmds[0] == "-@all"
    for deny in ("-@pubsub", "-@dangerous", "-@admin", "-scan", "-randomkey"):
        assert deny in cmds, deny
    # the deny rules come after the grants (Redis applies ACL rules left to right)
    assert max(cmds.index(c) for c in cmds if c.startswith("+")) < cmds.index("-@pubsub")
    assert "+@stream" in cmds and "+@all" not in cmds


def test_only_the_scanner_and_research_reach_the_research_bus():
    acl = _acl_users()
    assert "~sirb:intel:*" in acl["worker"] and "~sirb:intel:*" in acl["intel"]
    assert not any("sirb:intel" in r for r in acl["api"] + acl["health"] + acl["default"])
    assert not any("intel:budget" in r for r in acl["api"] + acl["worker"])


# ---- compose and secrets ---------------------------------------------------------------------------------------
def test_intel_worker_signs_in_as_intel_with_its_own_secret(compose):
    iw = compose["services"]["intel-worker"]
    env = iw["environment"]
    assert env["REDIS_USERNAME"] == "intel"
    assert env["REDIS_PASSWORD_FILE"] == "/run/secrets/redis_password"
    assert "@" not in env["REDIS_URL"]
    assert iw["secrets"] == [{"source": "redis_intel", "target": "redis_password"}]
    assert compose["secrets"]["redis_intel"]["file"] == "./secrets/redis_intel.pw"
    assert "redis_intel" in compose["services"]["redis"]["secrets"]
    assert "env_file" not in iw and "ports" not in iw          # no trading secrets, nothing published


def test_intel_worker_is_on_the_data_network_and_has_provider_egress(compose):
    assert set(compose["services"]["intel-worker"]["networks"]) == {"data", "edge"}


def test_make_secrets_creates_and_protects_the_intel_password():
    text = (ROOT / "deploy/redis/make_secrets.sh").read_text(encoding="utf-8")
    assert "redis_intel" in text.split("for name in", 1)[1].split(";", 1)[0]
    chown = next(x for x in text.splitlines() if x.startswith("chown 10001"))
    chmod = next(x for x in text.splitlines() if x.startswith("chmod 0400"))
    assert '"$D/redis_intel.pw"' in chown and '"$D/redis_intel.pw"' in chmod
    assert "secrets|secrets-staging)" in text          # only the production or the staging directory


def test_worker_env_allows_the_redis_credential_names():
    from app.intel.worker_env import forbidden_names

    assert forbidden_names({"REDIS_USERNAME": "intel", "REDIS_PASSWORD_FILE": "/run/secrets/redis_password"}) == []
    assert forbidden_names({"REDIS_PASSWORD": "x"}) == ["REDIS_PASSWORD"]     # a plaintext password is refused


# ---- the clients ------------------------------------------------------------------------------------------------
def _settings(tmp_path: Path, content: str | None, **kw) -> Settings:
    pw = tmp_path / "redis_password"
    if content is not None:
        pw.write_text(content, encoding="utf-8")
    return Settings(_env_file=None, redis_url="redis://redis:6379/0", redis_username="intel",
                    redis_password_file=str(pw), **kw)


def test_bus_signs_in_with_the_acl_user(tmp_path):
    from app.intel.bus import bus_from_settings

    bus = bus_from_settings(_settings(tmp_path, "s3cret/+\n"))
    kw = bus.r.connection_pool.connection_kwargs
    assert kw["username"] == "intel" and kw["password"] == "s3cret/+"
    asyncio.run(bus.close())


@pytest.mark.parametrize("content", [None, "", "  \n"])
def test_bus_refuses_unusable_credentials(tmp_path, content):
    from app.intel.bus import bus_from_settings

    with pytest.raises(RedisCredentialsError):
        bus_from_settings(_settings(tmp_path, content))


def test_bus_without_a_password_file_keeps_the_url(tmp_path):
    from app.intel.bus import bus_from_settings

    bus = bus_from_settings(Settings(_env_file=None, redis_url="redis://localhost:6379/0"))
    assert bus.r.connection_pool.connection_kwargs.get("password") is None
    asyncio.run(bus.close())


def test_scanner_turns_the_hand_over_off_on_unusable_credentials(tmp_path):
    from app.intel.remote import make_publisher

    s = _settings(tmp_path, None, intel_capture_enabled=True)
    assert make_publisher(s) is None                           # logged; the scanner itself keeps running


def test_scanner_publisher_uses_the_acl_user(tmp_path):
    from app.intel.remote import make_publisher

    pub = make_publisher(_settings(tmp_path, "pw", intel_capture_enabled=True))
    assert pub is not None
    assert pub.bus.r.connection_pool.connection_kwargs["username"] == "intel"
    asyncio.run(pub.bus.close())


def test_research_worker_refuses_to_start_without_usable_credentials(tmp_path, monkeypatch):
    from app.intel import worker

    s = _settings(tmp_path, "")
    monkeypatch.setattr(worker, "_isolate_settings", lambda: s)
    assert asyncio.run(worker._main()) == worker.EX_CONFIG
