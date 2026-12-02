# Test report (2026-12-02)

All runs on Windows 11, Python 3.12, from `backend/` unless noted. No real blockchain transaction was made: every
executor, RPC, aggregator and Redis in the tests is a fake; every database is a throwaway SQLite file.

## Backend test suite
| Run | Command | Dependencies | Result |
|-----|---------|--------------|--------|
| Baseline `development-v2` @ eade467 (before this work) | `C:/venvs/alpha/Scripts/python.exe -m pytest -q tests` | cryptography 46.0.7, pytest 8.4.2 | **415 passed, 1 failed** (`test_users.py::test_approval_gives_account_and_smart_wallets_never_leak`: eade467 made key export need 2FA, the test still expected it without) |
| After fixes, project venv | same | cryptography 46.0.7, pytest 8.4.2 | 434 passed, 7 failed: `test_curve_live.py` (a fix had landed in `_curve_skip` with a wrong variable). Fixed; `test_curve_live.py` + `test_security.py`: 41 passed |
| After fixes, upgraded deps | `<venv with requirements.txt>/python -m pytest -q tests` | cryptography 50.0.2, pytest 9.2.0, pyOpenSSL 26.5.1, webauthn 2.8.0 | **442 passed, 0 failed** (5 min 59 s) |
| Final, branch head | same | upgraded | **442 passed, 0 failed** (6 min 6 s), head of the PR |

`test_jupiter_gate_retries_429_and_spaces_calls` is timing-sensitive under load (known); it passed in these runs.

## New regression tests (`tests/test_security.py`, 23 tests)
SEC-01 NaN limits refused by the API (raw `NaN` / `Infinity` JSON) and by `check_limits`; engine never buys with NaN
limits · SEC-02 risk layer refuses impossible values; executor refuses before any network call · SEC-03 two sessions
racing one TOTP step (only one wins); code spent even when key export refuses; 2FA-enable and password-change limits ·
SEC-04 limiter fails closed when Redis is down; uses Redis when set; `X-Real-IP` only from trusted proxies ·
SEC-05 unknown withdrawal outcome blocks a resend until settled; signature stored before broadcast; one in-flight
per account at DB level; NaN amount refused · SEC-06 cursor moves before the swap (a crash never repeats it);
trading lease exclusive, renewable, released · SEC-09 Telegram owner group needs an owner sender · SEC-10 reset
token single use and expiry · SEC-11 no-store headers · SEC-12 oversized WebSocket message closes the socket ·
SEC-13 provider URLs https-only · SEC-14 price orders refuse non-finite values.
Also in `tests/test_eth_trader.py`: aggregator router / value / gas checks (SEC-07), broken ETH price (SEC-08),
unknown honeypot verdict (SEC-15); `tests/test_users.py`: key export needs two-step codes, `no-store`.

## Frontend
| Command (from `frontend/`) | Result |
|----------------------------|--------|
| `npm ci --no-audit --no-fund` | ok |
| `npm audit` / `npm audit --omit=dev` | found 0 vulnerabilities |
| `NEXT_PUBLIC_API_URL= npm run build` (Next.js 16, TypeScript) | compiled, TypeScript ok, 13 routes generated |

(The first build attempt inside the sandbox failed only because Google Fonts could not be downloaded; the same
command with network access passed.)

## Static and dependency scans
| Tool | Command | Result |
|------|---------|--------|
| pip-audit 2.10.1 | `pip-audit -r requirements.txt` (before) | 9 entries in 2 packages: cryptography 46.0.7 (GHSA-537c-gmf6-5ccf, PYSEC-2026-3552/3553/3554), pytest 8.4.2 (PYSEC-2026-1845) |
| pip-audit 2.10.1 | same, after the bump | No known vulnerabilities found |
| bandit 1.9.4 | `bandit -r app` | 0 high, 0 medium; 21 low (B105 Solana program ids, B311 `random` for tip-account choice and backoff jitter, B110/B112 try-except, B101 one assert): reviewed, false positives |
| Secret scan | regex scan of `git log -p --all` (228 commits) | none (npm integrity hashes and the ERC-20 Transfer topic only) |
| gitleaks / semgrep / trivy | not installed on this machine | not run |


## Phase 2 (final remediation, 2026-12-02)

| Run | Command | Result |
|-----|---------|--------|
| Validator on recorded fixtures + mutations | `python -m pytest -q tests/test_tx_guard.py` | 33 passed |
| Phase-2 regression tests | `python -m pytest -q tests/test_security_phase2.py` | 12 passed |
| Engine tests after wiring the validator | `python -m pytest -q tests/test_live.py` | 122 passed (fakes now build well-formed Jupiter / PumpSwap transactions: `tests/solana_fakes.py`) |
| Admin MFA | `python -m pytest -q tests/test_admin_login.py` | 3 passed |
| Full suite | `<venv with requirements.txt>/python -m pytest -q tests` (cryptography 50.0.2, pytest 9.2.0) | 488 passed, 0 failed (6 min 59 s) |
| Full suite again, branch head 9a85f99 / ce51043 | same | **488 passed, 0 failed** (5 min 12 s) |
| Frontend | `NEXT_PUBLIC_API_URL= npm run build` | compiled, TypeScript ok |
| npm audit | `npm audit` | found 0 vulnerabilities |
| pip-audit 2.10.1 | `pip-audit -r requirements.txt` | No known vulnerabilities found |
| bandit 1.9.4 | `bandit -q -r app -ll` | no medium / high findings |
| Semgrep | installed from PyPI into a throwaway venv | **not run**: Windows Application Control blocks `semgrep.exe` on this machine |
| gitleaks, trivy | — | **not available** (standalone binaries not installed; not downloaded) |

### Transaction fixtures
`backend/tests/fixtures/solana_tx/recorded.json`: unsigned transactions that the real Jupiter (lite-api swap/v1,
5) and PumpPortal (trade-local, 12) APIs built on 2026-12-02 for a freshly generated throwaway wallet, plus the
address lookup tables they reference (read from a public RPC). Nothing was signed or sent; no user wallet was
used. They cover Jupiter `route` buys and sells (including a multi-hop route creating 4 token accounts), PumpSwap
buys and sells, and PumpPortal's bonding-curve wrapper program (refused).

### What the tests do not prove
- The validator has not run on production traffic. Jupiter may answer with other instructions
  (`shared_accounts_route`, `exact_out_route`, new versions) that are refused until recorded and reviewed.
- No local validator (solana-test-validator) was used: simulation is mocked in tests; on production it uses the
  configured RPC.
- Unit tests do not replace the staged canary in DEPLOYMENT_CHECKLIST ("Live trading").
