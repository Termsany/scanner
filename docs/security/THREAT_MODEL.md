# Sirb threat model

## What we protect (by value)
1. **Funds in custodial trading wallets** (Solana accounts per user, the operator's accounts, the ETH trader wallet).
2. **Private keys**: `LIVE_PRIVATE_KEY*`, `ETH_PRIVATE_KEY` (environment), user wallet keys in `trading_accounts.key_enc`
   (Fernet, `LIVE_KEY_ENCRYPTION_KEY`), TOTP secrets (same Fernet key).
3. **Account control**: sessions (`alpha_session` cookie), passwords (scrypt), TOTP, passkeys, reset tokens.
4. **Trading integrity**: limits (size, budget, daily loss, admin caps), at-most-once execution, one trader per wallet.
5. **Confidential strategy**: which smart wallets are copied (never shown to users).
6. **Billing data** and the audit log.

## Actors
| Actor | Capability | Goal |
|-------|-----------|------|
| Anonymous internet user | HTTP to nginx, public API, WebSocket | Account takeover, DoS, scraping |
| Registered (pending/active) user | Own session | Reach other users' funds/data, bypass caps/limits, withdraw more than owned |
| Session thief (XSS, stolen laptop, malware) | Victim's cookie | Withdraw / export key |
| Telegram group member | Messages in the owner group | Sell positions, pause trading |
| Malicious token creator | Token name, symbol, image URL, pair URL (via DexScreener / RugCheck / GoPlus) | XSS in dashboard, prompt injection, fake "safe" verdicts |
| Compromised data/aggregator provider | Answers from Jupiter, PumpPortal, KyberSwap, DexScreener, RPC | Make us sign a draining transaction, mis-size trades |
| Operator mistake / bug | Config, two workers started, crash mid-swap | Double trades, unlimited exposure |
| Insider with server access | `.env`, database | Keys (out of scope for app controls; see custody) |

## Trust boundaries
```
Browser ──TLS──> nginx (rate limits, headers) ──> Next.js dashboard
                    └────────────────────────────> FastAPI (api)  ──> Postgres, Redis (compose network only)
Telegram ──HTTPS long poll──> worker/api (TelegramAlerts)
worker ──> Solana RPC / Helius Sender / Jupiter / PumpPortal / DexScreener / RugCheck
worker ──> Ethereum RPC / Flashbots / KyberSwap
```
- Everything that crosses from a provider is **untrusted input** (prices, routes, built transactions, token metadata).
- Only the worker holds trading keys at run time; the API holds them only for a withdrawal or the one-time key export.

## Threats and controls (STRIDE)
| # | Threat | Control (after this audit) | Residual |
|---|--------|---------------------------|----------|
| T1 | Credential stuffing / brute force on login, codes, coupons | Redis-shared counters per IP, email and user (fail closed), nginx 10 r/min on auth paths, scrypt | Distributed botnets below thresholds |
| T2 | Spoofed IP to dodge limits | `X-Real-IP` trusted only from `TRUSTED_PROXIES`; nginx overwrites XFF | — |
| T3 | TOTP replay / race | Atomic step consumption, ±1 step window | Real-time phishing proxy (use passkeys) |
| T4 | IDOR on positions, passkeys, accounts | Every `/api/me` query is scoped to the session's user/account; admin API behind admin session | Re-check on every new endpoint |
| T5 | Abuse of limits (NaN, huge values) | `StrictIn` models, finite checks, engine fail-closed, risk layer before signing | — |
| T6 | Double withdrawal / double swap | Withdrawal intent table + one in-flight per account, signature stored before broadcast, settle-before-retry; cursor before swap; DB lease | Solana buys with unknown outcome rely on reconciliation |
| T7 | Malicious provider transaction | Solana: `tx_guard` before signing and before sending (programs, transfers, token ops, accounts, amounts, fees) + simulation balance check; ETH: router allowlist, exact value, gas bounds | Unrecorded Jupiter instruction types are refused (trade fails) |
| T8 | Bad price data sizing trades | ETH price sanity range; chase limits (existing); hard USD ceiling | Solana quotes trusted for sizing within limits |
| T9 | Stored XSS from token metadata | https-only URLs (backend + frontend), React escaping, CSP | `unsafe-inline` scripts (R9) |
| T10 | CSRF | Cookie `SameSite=Strict`, JSON bodies, CORS allow-list | — |
| T11 | Clickjacking of withdraw/key pages | `frame-ancestors 'none'`, `X-Frame-Options: DENY` | — |
| T12 | Telegram group takeover of owner actions | Sender id must be on `TELEGRAM_OWNER_USER_IDS` in groups | — |
| T13 | Key export by session thief | Password + TOTP + 24 h lock after reset + one-time export + operator notice + no-store | Thief with password and TOTP device |
| T14 | DoS via WebSocket / API floods | Per-IP WS cap, message size/rate limits, nginx `limit_req` / `limit_conn` | Volumetric attacks (needs CDN) |
| T15 | Secrets leak via repo / logs / responses | `.env` ignored, history scanned clean, 422 bodies no longer echo input, keys never logged | Insider access to server |
| T16 | Prompt injection into the AI assistant | Owner-only, read-only tools, no signing access | Misleading answers (R8) |
| T17 | Supply chain | pip-audit, npm audit, bandit in CI; cryptography upgraded | Unpinned transitive versions |
| T18 | Admin account compromise | Admin login + mandatory second factor on every admin endpoint, shell-only recovery, audit log, Telegram notices | Phishing of password + live code (use passkeys) |
| T19 | Withdrawal to an attacker's address with stolen password + TOTP | Optional allowlist: new address waits 24 h, switching off locks withdrawals 24 h, owner notified | Users who don't turn it on |
