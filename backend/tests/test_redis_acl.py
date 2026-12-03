"""Redis ACL sign-in and isolation (docs/security/REDIS_ACL.md).

Unit level: the credentials reach the connection URL only through REDIS_PASSWORD_FILE, unusable credentials make
the sign-in limiter fail closed, and the cache falls back to memory. Static level: the compose file and the Redis
start script keep the network split and the least-privilege ACL rules. The live checks (a real Redis refusing
anonymous and cross-prefix access) are deploy/redis/acl_smoke.sh, run by CI's compose-smoke job.
"""
import asyncio
from pathlib import Path

import pytest
import yaml
from fastapi import HTTPException

from app import users
from app.cache import Cache
from app.config import RedisCredentialsError, Settings, redis_dsn

ROOT = Path(__file__).resolve().parents[2]


# ---- redis_dsn ------------------------------------------------------------------------------------------------
def test_no_password_file_leaves_the_url_unchanged():
    assert redis_dsn("redis://redis:6379/0", None, None) == "redis://redis:6379/0"
    assert redis_dsn("redis://redis:6379/0", "api", None) == "redis://redis:6379/0"
    assert redis_dsn(None, "api", "/nope") is None


def test_password_file_and_user_go_into_the_url(tmp_path):
    f = tmp_path / "pw"
    f.write_text("s3cr3t\n")
    assert redis_dsn("redis://redis:6379/0", "api", str(f)) == "redis://api:s3cr3t@redis:6379/0"


def test_credentials_are_percent_encoded_and_replace_any_in_the_url(tmp_path):
    f = tmp_path / "pw"
    f.write_text("p@ss:w/o#rd%")
    dsn = redis_dsn("redis://old:oldpw@redis:6379/2?socket_timeout=2", "us er", str(f))
    assert dsn == "redis://us%20er:p%40ss%3Aw%2Fo%23rd%25@redis:6379/2?socket_timeout=2"
    assert "oldpw" not in dsn


def test_ipv6_host_stays_bracketed(tmp_path):
    f = tmp_path / "pw"
    f.write_text("x")
    assert redis_dsn("redis://[::1]:6380/0", "api", str(f)) == "redis://api:x@[::1]:6380/0"


@pytest.mark.parametrize("content", [None, "", "  \n"])
def test_missing_or_empty_password_file_raises(tmp_path, content):
    f = tmp_path / "pw"
    if content is not None:
        f.write_text(content)
    with pytest.raises(RedisCredentialsError) as e:
        redis_dsn("redis://redis:6379/0", "api", str(f))
    assert str(tmp_path) not in str(e.value)       # no path or content in the message


def test_settings_reads_the_env_names(tmp_path, monkeypatch):
    f = tmp_path / "pw"
    f.write_text("abc")
    monkeypatch.setenv("REDIS_URL", "redis://redis:6379/0")
    monkeypatch.setenv("REDIS_USERNAME", "worker")
    monkeypatch.setenv("REDIS_PASSWORD_FILE", str(f))
    assert Settings(_env_file=None).redis_dsn() == "redis://worker:abc@redis:6379/0"


# ---- fail closed ----------------------------------------------------------------------------------------------
def _limiter_settings(monkeypatch, tmp_path, fail_closed=True):
    s = Settings(_env_file=None, redis_url="redis://redis:6379/0", redis_username="api",
                 redis_password_file=str(tmp_path / "missing"), rate_limit_fail_closed=fail_closed)
    monkeypatch.setattr(users, "get_settings", lambda: s)
    monkeypatch.setattr(users, "_redis_client", [])
    return s


def test_limiter_answers_503_when_credentials_are_unusable(monkeypatch, tmp_path):
    _limiter_settings(monkeypatch, tmp_path)
    for call in (users.too_many("k"), users.failed("k"), users.cleared("k")):
        with pytest.raises(HTTPException) as e:
            asyncio.run(call)
        assert e.value.status_code == 503
    assert users._redis_client == []                # never connected without credentials


def test_limiter_with_fail_open_setting_keeps_working_in_memory(monkeypatch, tmp_path):
    _limiter_settings(monkeypatch, tmp_path, fail_closed=False)
    assert asyncio.run(users.too_many("k-open")) is False


def test_cache_falls_back_to_memory_on_bad_credentials(tmp_path):
    s = Settings(_env_file=None, redis_url="redis://redis:6379/0", redis_username="worker",
                 redis_password_file=str(tmp_path / "missing"))
    c = Cache(s.redis_url, settings=s)
    assert c.backend == "memory"


# ---- compose: networks and secrets ----------------------------------------------------------------------------
@pytest.fixture(scope="module")
def compose():
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))


def test_data_network_is_internal_and_only_its_users_join_it(compose):
    assert compose["networks"]["data"]["internal"] is True
    nets = {name: set(svc.get("networks", [])) for name, svc in compose["services"].items()}
    assert nets["redis"] == {"data"} and nets["postgres"] == {"data"}
    assert nets["dashboard"] == {"edge"}
    assert "data" in nets["api"] and "data" in nets["worker"]
    assert {n for n, v in nets.items() if "data" in v} == {"redis", "postgres", "api", "worker", "intel-worker"}


def test_redis_publishes_no_port_and_postgres_none_to_the_world(compose):
    assert "ports" not in compose["services"]["redis"]
    for p in compose["services"]["postgres"].get("ports", []):
        assert str(p).startswith("127.0.0.1:")


def test_each_client_gets_only_its_own_secret_and_user(compose):
    svc = compose["services"]
    assert svc["api"]["environment"]["REDIS_USERNAME"] == "api"
    assert svc["worker"]["environment"]["REDIS_USERNAME"] == "worker"
    assert svc["api"]["secrets"] == [{"source": "redis_api", "target": "redis_password"}]
    assert svc["worker"]["secrets"] == [{"source": "redis_worker", "target": "redis_password"}]
    assert "secrets" not in svc["dashboard"]
    for name in ("api", "worker"):
        env = svc[name]["environment"]
        assert env["REDIS_PASSWORD_FILE"] == "/run/secrets/redis_password"
        assert not any("PASSWORD" in k and k != "REDIS_PASSWORD_FILE" and "redis" in k.lower() for k in env)
        assert "@" not in env["REDIS_URL"]          # no credentials in the URL
    for s in compose["secrets"].values():
        assert s["file"].startswith("./secrets/")


def test_secrets_directory_is_ignored_by_git():
    assert "secrets/" in (ROOT / ".gitignore").read_text(encoding="utf-8").split()


# ---- the Redis ACL --------------------------------------------------------------------------------------------
def _acl_users():
    text = (ROOT / "deploy/redis/start.sh").read_text(encoding="utf-8").replace("\\\n", " ")
    cmd = next(line for line in text.splitlines() if "redis-server" in line and "--user" in line)
    out = {}
    for chunk in cmd.split("--user ")[1:]:
        words = chunk.replace('"', " ").split()
        out[words[0]] = words[1:]
    return out


def test_default_user_is_off_and_no_one_gets_everything():
    acl = _acl_users()
    assert set(acl) == {"default", "health", "api", "worker", "intel"}
    # resetpass drops the default user's nopass flag: with nopass set, protected-mode refuses every remote client
    assert acl["default"][0] == "off" and "resetpass" in acl["default"] and "-@all" in acl["default"]
    for name, rules in acl.items():
        assert "allkeys" not in rules and "~*" not in rules and "+@all" not in rules and "nopass" not in rules
        assert "resetkeys" in rules and "resetchannels" in rules
    assert [r for r in acl["health"] if r.startswith("+")] == ["+ping"]


def test_only_the_worker_can_write_the_security_cache_and_live_prices():
    acl = _acl_users()
    assert "~sec:*" in acl["worker"] and "~livepx:*" in acl["worker"]
    assert not any(r.startswith(("~sec", "%W~sec", "%RW~sec", "%R~sec")) for r in acl["api"])
    assert "%R~livepx:*" in acl["api"] and "~livepx:*" not in acl["api"]
    assert not any(r.startswith(("~rl", "%")) for r in acl["worker"] if "rl:" in r)


def test_no_dangerous_or_admin_commands_and_api_cannot_publish():
    acl = _acl_users()
    start = (ROOT / "deploy/redis/start.sh").read_text(encoding="utf-8")
    assert '-@dangerous -@admin"' in start
    assert "-publish" in acl["api"] and "-spublish" in acl["api"]
    assert "-publish" not in acl["worker"]


def test_passwords_reach_redis_only_as_hashes():
    acl = _acl_users()
    for name in ("health", "api", "worker", "intel"):
        pw = [r for r in acl[name] if r.startswith("#") or r.startswith(">")]
        assert len(pw) == 1 and pw[0].startswith("#$"), (name, pw)
