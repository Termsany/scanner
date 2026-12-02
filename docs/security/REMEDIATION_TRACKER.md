# Remediation tracker

Status: **Fixed** (code + regression test on `development-v2`, not deployed), **Verified** (existing fix reviewed and
tested), **Open** (not fixed; owner decision or more work needed). Nothing here is deployed: deployment needs the
owner's OK (see DEPLOYMENT_CHECKLIST.md).

| ID | Sev | Title | Status | Test | Owner action |
|----|-----|-------|--------|------|--------------|
| SEC-05 | Critical | Withdrawal double send on unknown outcome | Fixed | test_security::test_sec05_* | Deploy |
| SEC-01 | High | NaN limits bypass caps / budget / loss | Fixed | test_sec01_* | Deploy; check existing rows (checklist) |
| SEC-02 | High | Risk layer before signing | Fixed | test_sec02_* | — |
| SEC-03 | High | TOTP replay race, missing limits | Fixed | test_sec03_*, test_users | — |
| SEC-04 | High | Per-process limits, spoofable IP | Fixed | test_sec04_* | Make sure Redis runs next to the API |
| SEC-06 | High | Swap repeated after crash; two traders | Fixed | test_sec06_* | Expect ≤ 2 min trading pause if a worker is killed hard |
| SEC-07 | High | ETH aggregator answer trusted | Fixed | test_eth_trader | Confirm KyberSwap router address before ETH live |
| SEC-08 | High | ETH buy sized from bad price | Fixed | test_eth_trader | — |
| SEC-09 | High | Telegram group members as owner | Fixed | test_sec09 | Set `TELEGRAM_OWNER_USER_IDS` if the owner chat is a group |
| SEC-15 | Medium | Unknown honeypot = safe (ETH) | Fixed (behavior change accepted by the owner, 2026-12-02) | test_eth_trader | — (keep `ETH_REQUIRE_KNOWN_SECURITY=true`) |
| SEC-13 | Medium | Provider URLs → XSS | Fixed | test_sec13 | — |
| SEC-11 | Medium | Cacheable account responses | Fixed | test_sec11 | — |
| SEC-12 | Medium | WebSocket limits | Fixed | test_sec12 | — |
| SEC-16 | Medium | 422 echo / 500 on NaN | Fixed | test_sec01 (422) | — |
| SEC-17 | Medium | cryptography / pytest CVEs | Fixed | full suite on upgraded set | Rebuild images |
| SEC-10 | Medium | Reset token race (d61b877) | Verified | test_sec10 | — |
| SEC-14 | Low | Orders NaN / mint before URL | Fixed | test_sec14 | — |
| SEC-18 | Low | CSP, image proxy | Fixed | frontend build | Check the pages after deploy (CSP) |
| SEC-19 | Low | Container / nginx hardening | Fixed | config only | Copy nginx conf, `nginx -t`, reload |
| SEC-20 | Low | No CI | Fixed | workflow | Enable Actions on the repo |
| SEC-21 | Info | Secrets in history | None found | — | — |
| bc42977 | — | Separate TOTP / password limits | Verified | test_sec03 | — |
| eade467 | — | MFA + cooldown for key export | Verified + frontend finished + test fixed | test_users, test_sec03 | — |
| R1 | High | Solana aggregator transactions signed without instruction checks | Open | — | Approve design: simulate + balance-delta check |
| R2 | Medium | Admin 2FA optional | Open | — | Turn on admin 2FA now; approve making it mandatory |
| R3 | Low | Passkey UV requirement | Verified (UV required) | — | Move challenges to Redis before multi-process API |
| R4 | Medium | Money as Float | Open | — | Approve a Numeric/base-unit migration |
| R5 | Medium | Single Fernet key next to DB | Open | — | Decide on KMS/HSM (custody change) |
| R6 | Medium | No withdrawal allowlist / delay | Open | — | Product decision |
| R7 | Low | ETH sell timeout retry; Solana unknown buys | Open | — | Monitor |
| R8 | Low | Assistant prompt injection | Open (accepted) | — | — |
| R9 | Low | CSP `unsafe-inline` | Open | — | Nonce-based CSP later |
| R10 | Low | Audit log not tamper-evident | Open | — | Ship logs off-host |
| R11 | Low | Postgres password fallback | Open | — | Set a strong `POSTGRES_PASSWORD` (checklist) |
| R12 | Low | Session lifetime / device list | Open | — | — |
