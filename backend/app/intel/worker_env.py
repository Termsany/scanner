"""Secret isolation for the research worker process (Phase 7).

The research worker reads market data and writes research tables. It never signs, sends or withdraws, so it must
not hold anything that could: wallet private keys, the key-encryption keys, trading-provider credentials, the
withdrawal or admin secrets, or messaging / billing credentials it has no use for.

Two layers:
* docker-compose gives the `intel-worker` service an explicit environment (no `env_file`), so the secrets in
  backend/.env never reach the container;
* this module checks at start-up anyway. If a forbidden variable is present, the worker refuses to start (exit
  code 78, EX_CONFIG) and names the variable, never its value. Settings are built with the .env file disabled, so
  a .env lying next to the code cannot leak secrets in either.
"""

from __future__ import annotations

import os
import re
from typing import Any, Mapping

# Names (case-insensitive) the worker must never receive. Patterns, so LIVE_PRIVATE_KEY_<ACCOUNT> is covered.
FORBIDDEN = (
    r".*PRIVATE_KEY.*",                 # LIVE_PRIVATE_KEY, LIVE_PRIVATE_KEY_<NAME>, ETH_PRIVATE_KEY
    r".*ENCRYPTION_KEY.*",              # LIVE_KEY_ENCRYPTION_KEY(S), LIVE_KEY_ENCRYPTION_KEY_ID
    r".*SECRET.*",
    r".*MNEMONIC.*", r".*SEED_PHRASE.*",
    r"LIVE_DASHBOARD_PASSWORD",
    r"LIVE_RPC_URL",                    # the trading RPC (may embed a paid key); research uses SOLANA_RPC_URL only
    r"JUPITER_API_KEY",                 # trading quotes / swaps
    r"PUMPPORTAL_API_KEY",              # trading account stream and transaction API
    r"ETH_RPC_URL",                     # the ETH trader's signing RPC
    r"WITHDRAW.*KEY.*", r".*WITHDRAW.*TOKEN.*",
    r"RESEND_API_KEY", r"TELEGRAM_BOT_TOKEN", r"LLM_API_KEY", r"ANTHROPIC_API_KEY", r"OPENAI_API_KEY",
    r"BIRDEYE_API_KEY",                 # discovery budget belongs to the scanner
    r"NOWPAYMENTS.*", r"STRIPE.*", r".*IPN.*",
    r"ADMIN_.*PASSWORD.*", r".*_PASSWORD$",
)
# Allowed even though a pattern above would match them: the research database URL carries its own (least-
# privilege) password, which is the worker's job.
ALLOWED = {"DATABASE_URL", "INTEL_DATABASE_URL", "POSTGRES_PASSWORD_FILE"}
_RX = [re.compile(p, re.I) for p in FORBIDDEN]

# Settings fields that must be empty in the worker's Settings object (defence in depth after env filtering).
FORBIDDEN_SETTINGS = ("live_private_key", "eth_private_key", "live_key_encryption_key", "live_key_encryption_keys",
                      "live_dashboard_password", "jupiter_api_key", "pumpportal_api_key", "resend_api_key",
                      "telegram_bot_token", "llm_api_key", "anthropic_api_key", "birdeye_api_key", "live_rpc_url",
                      "eth_rpc_url")


class SecretLeak(RuntimeError):
    pass


def forbidden_names(env: Mapping[str, str]) -> list[str]:
    out = []
    for k, v in env.items():
        if k.upper() in ALLOWED or v is None or v == "":
            continue
        if any(r.fullmatch(k) for r in _RX):
            out.append(k)
    return sorted(out)


def check_env(env: Mapping[str, str] | None = None) -> None:
    bad = forbidden_names(os.environ if env is None else env)
    if bad:
        raise SecretLeak("research worker refuses to start: trading / admin secrets present in its environment: "
                         + ", ".join(bad))


def check_settings(settings: Any) -> None:
    bad = [f for f in FORBIDDEN_SETTINGS if getattr(settings, f, None)]
    if bad:
        raise SecretLeak("research worker refuses to start: settings carry secrets: " + ", ".join(bad))


def worker_settings(env: Mapping[str, str] | None = None) -> Any:
    """Settings from the process environment only (no .env file), checked."""
    from app.config import Settings

    check_env(env)
    s = Settings(_env_file=None)
    if s.intel_database_url:
        s = s.model_copy(update={"database_url": s.intel_database_url})
    check_settings(s)
    return s
