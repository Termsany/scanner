# Sirb security audit (development-v2, 2026-12-02)

Scope: `backend/app` (FastAPI, SQLAlchemy, Redis, Solana and Ethereum signing), `frontend` (Next.js), `docker-compose.yml`,
Dockerfiles, `deploy/nginx`. The system holds real user funds (custodial trading wallets). Every finding below was
confirmed against the code before it was fixed. Line numbers refer to `development-v2` after the fix.

Severity: **Critical** = direct loss of funds or keys; **High** = loss of funds under realistic conditions, or an
auth/authorization bypass; **Medium** = defense weakened or a limited impact; **Low** = hardening.

| ID | Severity | Title | Status |
|----|----------|-------|--------|
| SEC-05 | Critical | Withdrawal can be sent twice on an unknown outcome | Fixed |
| SEC-01 | High | NaN / Infinity limits disable budget, daily-loss and admin caps | Fixed |
| SEC-02 | High | No last check before signing (risk layer) | Fixed (Solana tx content: see R1) |
| SEC-03 | High | Two-step code replay race; missing attempt limits | Fixed |
| SEC-04 | High | Attempt limits per process, reset on restart, spoofable client IP | Fixed |
| SEC-06 | High | Copy and ETH engines repeat a swap after a crash; two workers can trade one wallet | Fixed |
| SEC-07 | High | ETH aggregator answer signed blindly (router, value, calldata, approval) | Fixed |
| SEC-08 | High | ETH buy sized from an unchecked price quote | Fixed |
| SEC-09 | High | Telegram owner commands authorized by chat only (group members can sell / pause) | Fixed (needs config for groups) |
| SEC-15 | Medium | ETH trader treats an unknown honeypot verdict as safe | Fixed (behavior change, switchable) |
| SEC-13 | Medium | Provider URLs rendered as links/images (stored XSS via `javascript:`) | Fixed |
| SEC-11 | Medium | Account / key / balance responses cacheable | Fixed |
| SEC-12 | Medium | WebSocket: no per-IP cap, no message size or rate limit | Fixed |
| SEC-16 | Medium | Validation errors: 500 on NaN, request input echoed in 422 | Fixed |
| SEC-17 | Medium | Vulnerable dependencies (cryptography 46.0.7, pytest 8.4.2) | Fixed (see TEST_REPORT) |
| SEC-10 | Medium | Password reset token reuse race (commit d61b877) | Verified + test |
| SEC-14 | Low | Price orders accept NaN; mint used in a provider URL before validation | Fixed |
| SEC-18 | Low | No CSP; Next image optimizer open to any host | Fixed |
| SEC-19 | Low | Containers with default privileges; nginx forwards client X-Forwarded-For; no general API limit | Fixed |
| SEC-20 | Low | No CI: tests and audits never run automatically | Fixed (read-only workflow) |
| SEC-21 | Info | Secrets in files / git history | None found |

Remaining risks that were not fixed (design work, product decisions or production access needed) are listed at the
end (R1-R12) and tracked in `REMEDIATION_TRACKER.md`.

---

## SEC-05 Critical: withdrawal sent twice on an unknown outcome
- **CWE**: CWE-362 (race condition), CWE-754 (improper check for unusual conditions)
- **Where**: `backend/app/api/me.py` `withdraw` (line 438), `backend/app/live.py` `transfer_sol` (old), now `sign_transfer` (line 813)
- **Root cause**: the transfer was built, signed and sent in one call. Any exception (RPC timeout after the node had
  accepted it, or "sent but not confirmed in 40 s") was reported as *Withdrawal failed* (HTTP 502). Nothing was
  stored before the broadcast, and the only lock was an in-process `asyncio.Lock`. The user, told it failed, sends
  again with a fresh blockhash while the first transaction can still land.
- **Impact**: the same withdrawal executes twice (up to the wallet balance, including the fee reserve kept for open
  positions). Two API processes could also run two withdrawals at once.
- **Fix**: new table `withdrawals` (`backend/app/models.py`, `Withdrawal`). The intent row is written first; a partial
  unique index allows only one `pending | sent | unknown` row per account, across processes. The transaction is
  signed (`sign_transfer`), its signature and last valid block height are committed **before** the broadcast
  (`broadcast_transfer`). A send error never counts as failure: the signature status decides. An unclear outcome is
  stored as `unknown` and the user is told not to resend. The next withdrawal first settles every in-flight row
  (`_settle_withdrawals`, `tx_state`): confirmed, failed, or *expired* (blockhash past its last valid height with no
  trace of the signature, so it can never land). While one may still land, a new one is refused (409).
- **Tests**: `tests/test_security.py::test_sec05_*` (unknown outcome blocks a resend until settled; signature stored
  before broadcast; DB-level one-in-flight; NaN amount refused).
- **Status**: Fixed.

## SEC-01 High: NaN / Infinity limits bypass budget, daily-loss limit and admin caps
- **CWE**: CWE-20 (improper input validation)
- **Where**: `backend/app/api/me.py` `edit_my_account` (line 308); `backend/app/accounts.py` `check_limits` (line 125);
  `backend/app/live.py` `_skip_reason` (line 2083) and `_curve_skip` (line 2998)
- **Root cause**: FastAPI parses JSON with Python's `json`, which accepts the bare literals `NaN` and `Infinity`;
  Pydantic floats accepted them. Every check was written as "refuse if over" (`v > cap`, `max_open < size`,
  `max_loss <= 0`, `open_cost + size > max_open`, `loss <= -max_daily_loss`), and every comparison with NaN is False.
- **Impact**: any approved user could `PATCH /api/me/account` with `{"max_open_usd": NaN, "max_daily_loss_usd": NaN}`,
  pass the admin caps, and switch off the engine's budget and daily-loss checks for good: the bot then keeps buying
  until the wallet is empty.
- **Fix**: all request models of `api/me.py` and `api/live.py` now derive from `app.risk.StrictIn`
  (`allow_inf_nan=False`). `check_limits` refuses non-finite values and bounds the budget and loss. The cap check and
  the engine checks are written as "allow only if inside" (`not v <= cap`), so a NaN that got in another way is
  refused. The engine skips any buy when the account's limits are not finite positive numbers (fail closed).
- **Tests**: `test_sec01_nan_limits_refused_by_api_and_check_limits`, `test_sec01_engine_never_buys_with_nan_limits`.
- **Status**: Fixed.

## SEC-02 High: no last check before signing
- **CWE**: CWE-693 (protection mechanism failure)
- **Where**: new `backend/app/risk.py`; called from `JupiterExecutor.buy` (live.py line 1143), `JupiterExecutor.sell`
  (line 1484), `sign_transfer` (line 813), `EthSignalTrader.buy` (eth_trader.py)
- **Root cause**: limits lived in each caller (copy engine, curve bots, price orders, ETH trader). Nothing stopped a
  bad value from any path (NaN, zero, negative, absurd size, slippage over 100%) from reaching the signer.
- **Fix**: one module every buy, sell and withdrawal passes right before building/signing: finite positive amounts,
  hard ceilings (`RISK_MAX_TRADE_USD`, `RISK_MAX_WITHDRAW_SOL`), slippage in `0 < bps <= RISK_MAX_SLIPPAGE_BPS`,
  finite positive price limits, whole positive token amounts. Defaults sit at or above every value the pages accept,
  so no strategy changes.
- **Tests**: `test_sec02_risk_layer_refuses_impossible_values`, `test_sec02_executor_checks_before_any_network_call`.
- **Status**: Fixed. Instruction-level verification of Jupiter / PumpPortal transactions is **not** done (R1).

## SEC-03 High: two-step code replay race; missing attempt limits
- **CWE**: CWE-294 (capture-replay), CWE-367 (TOCTOU), CWE-307 (excessive attempts)
- **Where**: `backend/app/api/me.py` `_check_code` (line 387), `reveal_key` (351), `change_password` (154),
  `totp_enable` (628); `backend/app/users.py` `consume_totp_step` (line 259)
- **Root cause**: the used step was set on the in-memory `User` object and committed later. Two parallel requests
  with the same code both read the old `totp_last_step` and both passed. In `reveal_key` the code was not committed
  at all when the request then stopped on 409/423, so the same code stayed usable. `/2fa/enable` and
  `/password` had no attempt limit.
- **Fix**: the step is spent with one conditional `UPDATE ... WHERE totp_last_step < step` (row-locked on PostgreSQL),
  committed at once; zero rows = refused. `_confirm` now guards the password change; `/2fa/enable` counts failures.
- **Review of bc42977**: correct (separate `totp:` and `cf:` counters, cleared on success). Its counters lived in
  process memory, which SEC-04 fixes.
- **Review of eade467**: correct server side (MFA always, cooldown, no-store), but it broke
  `test_approval_gives_account_and_smart_wallets_never_leak` (still expected a key without a code) and the page still
  enabled "Show key" without two-step codes and during the cooldown. Test updated; frontend finished
  (`frontend/components/MeView.tsx`, `lib/api.ts`, `lib/i18n.tsx`).
- **Tests**: `test_sec03_*` (atomic spend across two sessions, code spent even when export refuses, enable and
  password-change limits), updated `tests/test_users.py`.
- **Status**: Fixed.

## SEC-04 High: attempt limits per process, reset on restart, spoofable client IP
- **CWE**: CWE-307, CWE-348 (use of less trusted source)
- **Where**: `backend/app/users.py` `ip_of` (line 125), `too_many` / `failed` / `cleared` (154+);
  `backend/app/api/live.py` `_legacy_password_ok` (41); `backend/app/api/ai.py` (52)
- **Root cause**: failure counters were a Python dict: every restart cleared them and each process had its own.
  `ip_of` trusted `X-Real-IP` from anyone; the AI endpoint used the TCP peer (nginx), so all users shared one bucket.
- **Fix**: counters in Redis (`rl:<key>`, INCR + 15 min expiry) when `REDIS_URL` is set; if Redis is set but
  unreachable the endpoints answer 503 (`RATE_LIMIT_FAIL_CLOSED=true`). `X-Real-IP` is read only from
  `TRUSTED_PROXIES` (loopback and private ranges by default). The admin shared password uses the same limiter.
- **Tests**: `test_sec04_limiter_fails_closed_when_redis_is_down`, `test_sec04_limiter_uses_redis_when_set`,
  `test_sec04_x_real_ip_only_from_trusted_proxy`.
- **Status**: Fixed.

## SEC-06 High: swap repeated after a crash; two workers on one wallet
- **CWE**: CWE-662 (improper synchronization), CWE-841
- **Where**: `backend/app/live.py` `CopyEngine.step` (line 2050), `hold_lease` (1713), `LiveTrader.run_forever` (3374);
  `backend/app/eth_trader.py` `entries` (195), `run_forever`
- **Root cause**: the cursor moved past a leader trade (or ETH signal) only **after** its swap. A crash or restart
  between broadcast and commit processed the trade again: a second buy (the "already holding" check reads positions,
  which were not written yet). Nothing stopped a second worker process (a second container, a manual run) from
  trading the same wallets at the same time.
- **Fix**: at-most-once: the cursor is committed before the swap is sent. A swap that landed without its position is
  picked up by the existing wallet reconciliation (`_reconcile`, `_adopt_hand_buys`). A database lease
  (`tracker_cursors` row `lease:live-trader` / `lease:eth-trader`, compare-and-swap, 120 s TTL, renewed every cycle,
  released on clean stop) lets only one worker trade; a worker that loses it stops every engine.
- **Tests**: `test_sec06_cursor_moves_before_the_swap`, `test_sec06_trading_lease_is_exclusive`.
- **Status**: Fixed.

## SEC-07 High: ETH aggregator answer signed blindly
- **CWE**: CWE-345 (insufficient verification of data authenticity)
- **Where**: `backend/app/eth_trader.py` `send_swap` (line 390), `_router` (383), `ensure_allowance`
- **Root cause**: the KyberSwap `/route/build` answer chose the contract (`routerAddress`), the ETH value
  (`transactionValue`), the calldata and the gas, and `ensure_allowance` gave that address an unlimited approval.
- **Impact**: a compromised or spoofed API answer could send the wallet's ETH or tokens anywhere.
- **Fix**: router must be on `ETH_ROUTER_ALLOWLIST` (KyberSwap MetaAggregationRouterV2 by default), the ETH value must
  equal exactly what the trader meant to spend (the buy amount, 0 for a sell), gas must be in 21k..3M; otherwise
  nothing is signed. Approvals go only to an allowed router.
- **Tests**: `tests/test_eth_trader.py::test_aggregator_answer_is_untrusted_router_and_value_checked` (+ updated signing test).
- **Status**: Fixed. Calldata itself is not decoded (R1).

## SEC-08 High: ETH buy sized from an unchecked price quote
- **CWE**: CWE-20, CWE-1286
- **Where**: `backend/app/eth_trader.py` `eth_usd` (line 97), `buy`
- **Root cause**: `wei = ETH_TRADE_USD / eth_usd`, with `eth_usd` taken from one aggregator quote. A near-zero price
  means a huge buy.
- **Fix**: the price must be finite and inside `ETH_USD_SANE_MIN..MAX` (200..100,000); the buy also passes `check_buy`.
- **Test**: `test_broken_eth_price_never_sizes_a_buy`.
- **Status**: Fixed.

## SEC-09 High: Telegram owner commands authorized by chat only
- **CWE**: CWE-285 (improper authorization)
- **Where**: `backend/app/telegram_alerts.py` `owner_chat_ok` (line 37), `_is_owner` (770), command loop
- **Root cause**: "owner" meant "the message came from `TELEGRAM_CHAT_ID`". When that chat is a group or channel,
  every member could press Sell buttons, run `/live off|on`, `/sell`, manage tracking and alerts.
- **Fix**: in a group/channel (negative chat id) the sender's user id must be on `TELEGRAM_OWNER_USER_IDS`; with the
  list empty, owner actions in a group are refused. A private chat (positive id) is unchanged.
- **Test**: `test_sec09_owner_group_needs_an_owner_sender`.
- **Status**: Fixed. **Config needed** if the owner chat is a group (see DEPLOYMENT_CHECKLIST).

## SEC-15 Medium: unknown honeypot verdict counted as safe (ETH)
- **CWE**: CWE-636 (not failing securely)
- **Where**: `backend/app/eth_trader.py` `skip_reason` (line 222)
- **Fix**: `is_honeypot is None` → no real-money buy (`ETH_REQUIRE_KNOWN_SECURITY=true`; set false for the old
  behavior). The Solana screener was already fail-closed (`LIVE_SCREEN_FAIL_CLOSED`), and the scoring engine already
  scores unknown as 0 points.
- **Test**: `test_unknown_honeypot_verdict_is_not_safe`. **Behavior change**: fewer ETH entries when security data is missing.

## SEC-13 Medium: provider URLs rendered as links and images
- **CWE**: CWE-79
- **Where**: `backend/app/scanner_worker.py` `_https` (line 84) on `image_url` / `pair_url`;
  `frontend/lib/format.ts` `safeUrl`; `components/TokenInspector.tsx`, `components/Badges.tsx`
- **Root cause**: DexScreener's `info.imageUrl` and `url` were stored as given and rendered in `href` / `src`.
  A `javascript:` URL in a token's metadata would run in the dashboard's origin on click (cookies are httpOnly, but
  the page can call `/api/me/*` as the user).
- **Fix**: only plain `https://` URLs without quotes, spaces or angle brackets are stored; the frontend applies the same
  rule again before rendering. React escapes text, and no `dangerouslySetInnerHTML` exists.
- **Test**: `test_sec13_provider_urls_must_be_plain_https`.

## SEC-11 Medium: account responses cacheable
- **CWE**: CWE-525
- **Where**: `backend/app/main.py` `security_headers` (line 107)
- **Fix**: every `/api/me*` and `/api/live*` response gets `Cache-Control: no-store`, plus `nosniff`, `DENY` framing and a
  referrer policy on all API responses.
- **Test**: `test_sec11_account_responses_are_never_cached`.

## SEC-12 Medium: WebSocket limits
- **CWE**: CWE-770
- **Where**: `backend/app/ws.py` `handle` (line 107); nginx `limit_conn`
- **Fix**: 20 connections per IP (of 1,000 total), 2 KB per client message, 30 messages per 10 s; violations close
  the socket (1008). The feed is public market data; no account data goes over it.
- **Test**: `test_sec12_websocket_oversized_message_closes`.

## SEC-16 Medium: validation error handling
- **CWE**: CWE-209
- **Where**: `backend/app/main.py` `validation_error` (line 97)
- **Root cause**: FastAPI's default 422 body echoes the input: a refused NaN could not be serialized (HTTP 500), and
  refused bodies (passwords, codes) were echoed back.
- **Fix**: 422 with type / location / message only.

## SEC-17 Medium: vulnerable dependencies
- **CWE**: CWE-1395
- **Where**: `backend/requirements.txt`
- **Found** (pip-audit 2.10.1): `cryptography 46.0.7`: GHSA-537c-gmf6-5ccf (bundled OpenSSL, fixed 48.0.1),
  PYSEC-2026-3552 (PKCS7 decrypt oracle, 50.0.0), PYSEC-2026-3553 (chain-building blowup, 49.0.0), PYSEC-2026-3554
  (name constraints with wildcard, 49.0.0). `pytest 8.4.2`: PYSEC-2026-1845 (tmp dir, dev only).
  The app uses cryptography for Fernet only (none of the vulnerable APIs directly), but the bundled OpenSSL counts.
- **Fix**: `cryptography>=50,<51`, `pytest>=9.0.3,<10`. Resolves with webauthn 2.8.0 / pyOpenSSL 26.5.1; the full
  suite was run on the upgraded set (TEST_REPORT).
- npm audit: 0 vulnerabilities. Bandit: no medium/high (low: false positives on Solana program ids, `random` for a
  tip account choice, `try/except/pass`).

## SEC-10 Medium: password reset token reuse (commit d61b877)
- **CWE**: CWE-367
- **Where**: `backend/app/users.py` `use_reset_token` (line 299)
- **Review**: correct. One `UPDATE ... WHERE used_at IS NULL AND expires_at >= now RETURNING user_id`, so two parallel
  uses cannot both succeed; works on PostgreSQL and SQLite >= 3.35. Expired tokens are refused in the same statement.
- **Test**: `test_sec10_reset_token_single_use_and_expiry`. **Status**: Verified.

## SEC-14 Low: price orders
- **Where**: `backend/app/orders.py` `validate` (line 56); `backend/app/api/live.py` `place_order` (line 714)
- **Fix**: non-finite prices/amounts refused; the mint is validated before it is put into the DexScreener URL.
  Admin-only endpoint. **Test**: `test_sec14_order_validation_refuses_non_finite`.

## SEC-18 Low: CSP and image proxy
- **Where**: `frontend/next.config.ts`
- **Fix**: CSP (`default-src 'self'`, API origins in `connect-src`, `object-src 'none'`, `frame-ancestors 'none'`,
  `form-action 'self'`), nosniff, DENY, Permissions-Policy. The unused `images.remotePatterns: "**"` (any host through
  `/_next/image`) is removed. `script-src` keeps `'unsafe-inline'` (Next.js bootstrap; R9).

## SEC-19 Low: container and proxy hardening
- **Where**: `docker-compose.yml`, `deploy/nginx/alpha-scanner.conf`
- **Fix**: api, worker and dashboard run with `no-new-privileges` and `cap_drop: ALL`; Redis `protected-mode`,
  `no-new-privileges`; Postgres and Redis publish no ports (unchanged). nginx: `server_tokens off`, overwrite
  `X-Forwarded-For` (a client chain is never forwarded), a general `/api/` limit (20 r/s, burst 40), WebSocket
  `limit_conn 20` per IP, and the strict sign-in limit now also covers coupon and passkey sign-in.

## SEC-20 Low: CI
- **Where**: `.github/workflows/ci.yml`
- **Fix**: backend tests, pip-audit, bandit (-ll), npm audit (high), frontend build. `permissions: contents: read`,
  `persist-credentials: false`, no secrets, no deploy step.

## SEC-21 Info: secrets
- Every blob in all 228 commits of every branch was scanned for Telegram bot tokens, Anthropic/OpenAI keys,
  64-byte Solana keys (base58 and JSON byte arrays), 32-byte hex keys, Fernet keys, AWS/GitHub/Resend tokens and
  `*_KEY=` / `*_PASSWORD=` assignments. The only hits were npm `integrity` hashes, the ERC-20 Transfer event topic
  and example placeholders (`POSTGRES_PASSWORD=change-me`). `.env` files are git-ignored. No history rewrite needed.
  gitleaks, semgrep and trivy were not installed on this machine; the scan was done with the patterns above.

---

## Remaining risks (not fixed)

- **R1 (High)** Solana swaps built by Jupiter / PumpPortal are signed without checking their instructions. A compromised
  aggregator or a TLS-intercepting attacker could return a transaction that also transfers SOL or tokens away.
  Mitigation to build: simulate every externally built transaction and refuse when the wallet's SOL/token deltas
  differ from the quote, or allowlist program ids. Needs careful testing against real routes (not done: no real
  transactions in this audit). ETH: calldata is not decoded (router allowlist and exact value limit the damage).
- **R2 (Medium)** Admin two-step codes are optional; the admin can approve users, reset a user's 2FA (which locks
  withdrawals for 24 h), change caps, sell and pause. Recommend: require admin 2FA (setting), step-up code for
  reset-2fa and caps.
- **R3 (Low, verified)** Passkey sign-in stands in for the admin code by design. Checked: registration and
  sign-in both require user verification (`app/passkeys.py` lines 60, 71, 79, 89). Challenges live in process memory
  (`_pending`): fine for one API process, move to Redis before running several.
- **R4 (Medium)** Money is stored as `Float` (USD, SOL, P&L). The new `withdrawals` table uses integer lamports;
  moving existing columns to `Numeric`/base units is a data migration (not done without approval).
- **R5 (Medium)** Custody: private keys are Fernet-encrypted with one key in the server environment, next to the
  database. No HSM/KMS, no per-user key. Unchanged (custody model is out of scope without approval).
- **R6 (Medium)** No withdrawal address allowlist or first-use delay (product decision). Today: password + TOTP +
  24 h lock after password/2FA reset + Telegram notice to the operator.
- **R7 (Low)** ETH sell confirmation timeout leaves the position open and a later sell may be attempted (gas only;
  balance bounds it). Solana unknown buy outcomes rely on the wallet reconciliation.
- **R8 (Low)** Telegram assistant reads token names written by anyone (prompt injection). It is owner-only and has
  read-only tools, so the impact is a misleading answer.
- **R9 (Low)** CSP allows inline scripts (Next.js without nonces).
- **R10 (Low)** Audit log is in the same database (not tamper-evident); alerts go to Telegram only.
- **R11 (Low)** `docker-compose.yml` falls back to the Postgres password `alpha` when `POSTGRES_PASSWORD` is unset
  (no port is published). Kept to avoid breaking a running database; see DEPLOYMENT_CHECKLIST.
- **R12 (Low)** Sessions last 14 days, are not bound to a device, and have no "sign out other devices" button besides
  changing the password.
