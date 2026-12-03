"""Research worker security (Phase 9): adversarial checks that the research side cannot reach live trading,
signing, withdrawals or private wallet data, and that what it logs and reports carries no credentials."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
INTEL = BACKEND / "app" / "intel"
RESEARCH_API = [BACKEND / "app" / "api" / f for f in ("research.py", "research_sm.py", "research_early.py",
                                                       "research_alpha.py")]
# modules that can sign, send, move funds or read keys / private user data
DANGEROUS = ("app.live", "app.eth_trader", "app.accounts", "app.passkeys", "app.curve_live", "app.sniper",
             "app.paper", "app.orders", "app.api.live", "app.api.me", "app.api.withdraw", "app.withdraw",
             "solders.keypair", "nacl.signing", "eth_account")
# In the worker process: no trading / account / withdrawal module. (The solders *library* is loaded through
# app.solana_pda for PDA maths; it holds no key, and the worker's settings hold none: checked below.)
RUNTIME_DANGEROUS = tuple(d for d in DANGEROUS if d not in ("solders.keypair",))
CALLS = ("send_transaction", "sendTransaction", "sendRawTransaction", "sign_transaction", "signTransaction",
         "VersionedTransaction(", "Keypair.from", "from_base58_string", "decrypt_key", "withdraw(")


def _imports(p: Path) -> set[str]:
    out: set[str] = set()
    for n in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
        if isinstance(n, ast.Import):
            out |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.module:
            out.add(n.module)
    return out


def _imports_from(p: Path) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for n in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
        if isinstance(n, ast.ImportFrom) and n.module:
            out.setdefault(n.module, set()).update(a.name for a in n.names)
    return out


def test_no_research_module_imports_signing_sending_or_key_code():
    files = list(INTEL.rglob("*.py")) + RESEARCH_API
    bad = {}
    for p in files:
        names = _imports_from(p)
        # the research API's only use of app.api.live: the admin + second-factor gate, in the API process
        ok_auth = p in RESEARCH_API and names.get("app.api.live") == {"check_password"}
        hit = [m for m in _imports(p) if any(m == d or m.startswith(d + ".") for d in DANGEROUS)
               and not (m == "app.api.live" and ok_auth)]
        src = p.read_text(encoding="utf-8")
        hit += [c for c in CALLS if c in src]
        if hit:
            bad[str(p.relative_to(BACKEND))] = hit
    assert bad == {}, bad


def test_worker_process_loads_no_signing_or_trading_module_even_with_every_engine_on():
    env = {k: v for k, v in os.environ.items() if not any(x in k.upper() for x in ("KEY", "SECRET", "PASSWORD"))}
    env.update({f"INTEL_{x}_ENABLED": "true" for x in ("CAPTURE", "OUTCOMES", "SM", "EARLY", "DISCOVERY",
                                                         "ALPHA_V2", "QUOTES")})
    code = ("import sys, app.intel.worker as W; s = W._isolate_settings(); "
            "jobs = W.default_jobs(s, None, None, None); "
            "bad = sorted(m for m in sys.modules if any(m == d or m.startswith(d + '.') for d in %r)); "
            "import app.intel.worker_env as E; keys = [k for k in E.FORBIDDEN_SETTINGS if getattr(s, k, None)]; "
            "print(len(jobs), bad + keys)" % (RUNTIME_DANGEROUS,))
    r = subprocess.run([sys.executable, "-c", code], cwd=BACKEND, env=env, capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, r.stderr[-800:]
    n, bad = r.stdout.strip().split(" ", 1)
    assert int(n) >= 4 and bad == "[]", r.stdout


def test_hostile_environment_cannot_smuggle_a_key_into_the_worker():
    import pytest

    from app.intel.worker_env import SecretLeak, worker_settings

    for name in ("LIVE_PRIVATE_KEY", "LIVE_KEY_ENCRYPTION_KEY", "JUPITER_API_KEY", "ETH_PRIVATE_KEY",
                 "INTEL_PRIVATE_KEY", "SOME_SECRET", "SEED_PHRASE"):
        with pytest.raises(SecretLeak):
            worker_settings({"DATABASE_URL": "sqlite+aiosqlite:///x.db", name: "x"})


def test_worker_status_and_flag_warnings_carry_no_credentials():
    from app.config import Settings
    from app.intel.bus import MemoryBus
    from app.intel.worker import ResearchWorker, flag_warnings

    s = Settings(_env_file=None).model_copy(update={
        "database_url": "postgresql+asyncpg://sirb_intel:topsecretpw@db:5432/alpha",
        "redis_url": "redis://:redispw@redis:6379/0", "solana_rpc_url": "https://rpc.example/?api-key=rpckey123"})
    w = ResearchWorker(s, MemoryBus(), None, consumer="t", jobs=[])
    blob = json.dumps(w.status(), default=str) + json.dumps(flag_warnings(s))
    for secret in ("topsecretpw", "redispw", "rpckey123", "postgresql+asyncpg://", "redis://"):
        assert secret not in blob
