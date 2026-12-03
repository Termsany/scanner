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
| SEC-22 (R1) | High | Solana swap transactions signed without instruction checks | Fixed (phase 2) |
| SEC-23 (R2) | Medium | Admin two-step codes optional | Fixed (phase 2) |
| SEC-24 (R5) | Medium | One unversioned wallet encryption key, no rotation | Fixed: versioned keys + rotation tool (not run) |
| SEC-25 (R4) | Medium | Float money arithmetic in billing and withdrawals | Partly fixed: exact conversions; DB migration designed, not run |
| SEC-26 (R6) | Medium | No withdrawal address allowlist | Fixed (optional, per user) |
| SEC-27 | Medium | Billing sizes a SOL transfer from an unchecked price; no stored signature | Fixed (phase 2) |
| SEC-28 | Low | In-flight withdrawal without last valid height blocks the account forever (review) | Fixed (phase 2) |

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
- **Fix**: api, worker and dashboard run with `no-new-privileges` and `cap_drop: ALL`; Redis `no-new-privileges`
  (`protected-mode yes` was removed again: with no password it refused the api and worker containers, which the
  CI compose-smoke job showed; Redis is isolated by publishing no port, and a password is a follow-up); Postgres and Redis publish no ports (unchanged). nginx: `server_tokens off`, overwrite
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

## Phase 2 (final remediation)

### SEC-22 High (was R1): Solana swap transactions signed blindly
- **CWE**: CWE-345, CWE-347
- **Where**: new `backend/app/tx_guard.py`; `backend/app/live.py` `_guard`, `_send` (Jupiter), `_sign_direct`
  (PumpPortal), `_local_tx` (our pump.fun builder), `_send_tx` (every send), `_simulate_check`
- **Root cause**: the Jupiter `swapTransaction` and PumpPortal `trade-local` answers were signed as received.
- **Fix**: every externally built transaction is decoded (legacy and v0; lookup tables resolved, unresolvable =
  refused) and checked **before it is signed** and again **right before it is broadcast**: one signer = our wallet as
  fee payer; program allowlist (Compute Budget, System, SPL Token/Token-2022, ATA, Jupiter v6 `route`, pump.fun,
  PumpSwap; `LIVE_TX_EXTRA_PROGRAMS` for more); System transfers only to our own wrapped-SOL account (within the
  spend limit), to a Sender tip account (within the tip) or to PumpPortal's fee account (within
  `PUMPPORTAL_FEE_MAX_PCT`, PumpPortal transactions only); SPL Token only SyncNative and CloseAccount of our own
  wrapped SOL back to us (Transfer, Approve, SetAuthority, Burn, other closes refused); ATA creates only our own
  accounts (max 4); priority fee capped; exactly one swap instruction, and it must name our wallet, our token
  accounts, the coin we asked for, an input within what we asked, a spend limit within slippage (buys), a non-zero
  minimum output (sells), slippage within `LIVE_MAX_SLIPPAGE_BPS`, no Jupiter platform fee. Jupiter swaps are then
  simulated and the wallet's SOL/token changes checked (PumpPortal/local were already simulated); a simulation that
  can't run refuses the swap. A send with no expectation is refused.
- **Route disabled**: PumpPortal sends pump.fun bonding-curve trades through its own wrapper program
  (`FAdo9NCw1ssek6Z6yeWzWjhLVsr8uiCwcWNUnKgzTnHe`), and its recorded sell carries a minimum output of 0 (no slippage
  protection). It is not on the allowlist, so that route is refused; those trades use our own pump.fun builder
  (validated too) or Jupiter.
- **Evidence**: 17 transactions recorded on 2026-12-02 from the real Jupiter and PumpPortal APIs for a throwaway
  wallet (`backend/tests/fixtures/solana_tx/recorded.json`, never signed or sent): every Jupiter and PumpSwap one
  passes; the wrapper-program ones are refused; 16 malicious variants of real transactions are refused.
- **Tests**: `tests/test_tx_guard.py` (33), `tests/test_security_phase2.py::test_r1_*` (4), updated `test_live.py` fakes
  (`tests/solana_fakes.py`). **Limit**: fixtures cover Jupiter `route` and PumpSwap only. A Jupiter answer using
  another instruction (`shared_accounts_route`, `exact_out_route`, a future v2) is refused (the buy fails, fail
  closed); watch the worker log for "refused before signing" after deploy.

### SEC-23 Medium (was R2): admin two-step codes optional
- **Where**: `backend/app/api/live.py` `check_password`, `admin_me`; `backend/app/users.py` `new_session`,
  `session_row`; `backend/app/models.py` `UserSession.mfa`; `backend/app/api/me.py` login / passkey / 2FA enable /
  password change; `frontend/components/AdminAuth.tsx`
- **Fix**: `ADMIN_REQUIRE_2FA=true` (default): every admin endpoint (wallets, trading, users, billing, audit) needs an
  admin session signed in with a second factor (two-step code or passkey). Enrollment without lockout: the admin
  can still sign in with the password, the account menu shows "Turn on two-step codes (required)", and the code
  that turns 2FA on upgrades that session. Sessions made before 2FA stay locked out of admin endpoints. Recovery:
  `python -m app.admin_tools reset-2fa <email>` from the server shell. The legacy shared password works only for
  the first setup, before any admin login exists.
- **Test**: `test_admin_login.py::test_admin_pages_need_a_second_factor_with_safe_enrollment_and_recovery`.

### SEC-24 Medium (was R5): wallet encryption keys
- **Where**: `backend/app/accounts.py` (`encryption_keys`, `encrypt_key`, `decrypt_key`, `key_id_of`, `reencrypt`),
  `backend/app/admin_tools.py rotate-keys`
- **Fix**: versioned keys. `LIVE_KEY_ENCRYPTION_KEY` is id `v1` and keeps the exact old storage format (bare Fernet
  token: a rollback still reads every row). Other ids (`LIVE_KEY_ENCRYPTION_KEYS` JSON, `LIVE_KEY_ENCRYPTION_KEY_ID`)
  write `k:<id>:<token>`. `rotate-keys` is a dry run by default; `--apply` re-encrypts all wallet keys and two-step
  secrets in one transaction, decrypting each new value back first. **Not run on production; no key rotated.**
- **Tests**: `test_r5_*`. Custody model unchanged (one server-side key set; no KMS/HSM).

### SEC-25 Medium (was R4): money precision
- **Where**: new `backend/app/money.py`; `billing.charge`, `billing.discount`, `billing.collect`; withdrawal amounts
- **Fix**: SOL→lamports and USD→lamports conversions are exact (Decimal from the shortest text form; withdrawals
  round down, bills round up); bill amounts are whole cents rounded half-up (float `round()` rounded 2.675 to 2.67).
  New tables use integer base units (`withdrawals.lamports` BigInteger); token amounts were already integer strings.
- **Not done (needs approval)**: changing existing `Float` USD columns (`live_positions.cost_usd`, `pnl_usd`, bills…)
  to `Numeric`. Migration plan in SECURITY_ARCHITECTURE.md (additive shadow columns, backfill, dual-write, switch).
- **Tests**: `test_money_conversions_are_exact`, `test_bill_amounts_are_whole_cents_rounded_half_up`.

### SEC-26 Medium (was R6): withdrawal address allowlist
- **Where**: `backend/app/models.py` `WithdrawAddress`, `User.withdraw_allowlist_on`; `backend/app/api/me.py`
  `/withdraw-addresses`, `/withdraw-allowlist`, `withdraw`; `frontend/components/MeView.tsx` `AllowlistCard`
- **Fix**: optional per user. Every change needs password + a two-step code; addresses are validated (base58,
  32-byte key, not the trading wallet); a new address is usable after `WITHDRAW_ADDRESS_COOLDOWN_HOURS` (24);
  turning the list off locks withdrawals for `WITHDRAW_LOCK_HOURS`; every change is audited, the user is told
  (Telegram if linked, else email) and the operator is told; changes take a row lock on the user and a unique
  (user, address) constraint stops duplicates. With the list on, a withdrawal to any other address is refused.
- **Tests**: `test_allowlist_mfa_cooldown_enforcement_and_audit`, `test_allowlist_needs_two_step_codes`.

### SEC-27 Medium: billing transfer
- **Where**: `backend/app/billing.py` `collect`
- **Fix**: the SOL price must be finite and inside `RISK_SOL_USD_MIN..MAX` (5..10,000), or the bill waits; the
  transfer is signed first and its signature stored on the bill before the broadcast (a "check" bill names the
  transaction). The existing "sending is never resent" rule is kept.
- **Test**: `test_billing_refuses_a_broken_sol_price`.

### SEC-28 Low: withdrawal settle without a last valid height (found in the review)
- **Where**: `backend/app/api/me.py` `_settle_withdrawals`
- **Fix**: with no last valid height, a row with no trace of its signature after 10 minutes is settled as expired.
- **Test**: `test_review_withdrawal_without_last_valid_height_expires_by_age`.

### Independent review of the first-phase fixes
| Area | Result |
|------|--------|
| Withdrawal reconciliation | Correct; one gap fixed (SEC-28). RPC errors while settling fail closed (500, nothing sent). |
| Transaction idempotency | Cursors commit before the swap (at most once); manual sells clear their flag first; ETH same. A swap that landed without a position relies on the wallet reconciliation. |
| Worker leases | Compare-and-swap, 120 s TTL, renewed every ≤ 30 s, released on clean stop. Limits: wall-clock based (hosts must share a clock); if a worker's loop stalls > 120 s another may take over and both trade for up to one cycle (30 s). |
| Redis fail-closed | Correct (503). Needs Redis ≥ 7 (`EXPIRE ... NX`); compose ships redis:7. |
| Atomic TOTP | Correct (conditional UPDATE + commit; tested with two sessions). |
| Risk enforcement on all signing paths | Buy, sell, withdrawal, billing transfer and ETH buy pass `app/risk.py`; every Solana swap also passes `tx_guard`. |
| Ethereum router validation | Correct (router allowlist, exact value, gas bounds, sane price). Calldata not decoded. |
| Telegram authorization | Correct; sender set per update, channel posts (no sender) refused in a group. |
| Rollback safety | New tables/columns are additive; v1 key format unchanged; a rollback after `rotate-keys --apply` to a new key id would make those rows unreadable to old code (see ROLLBACK_PLAN). |

## Remaining risks (not fixed)

- **R1-residual (Medium)** Fixture coverage is Jupiter `route` and PumpSwap. Other Jupiter instructions are refused
  (trades fail instead of going through); the validator has not run against live production traffic yet.
- **R4-residual (Medium)** Existing USD columns are still `Float` (migration designed, not executed).
- **R5-residual (Medium)** Custody: all keys open with server-side keys next to the database (no KMS/HSM).
- **R3 (Low, verified)** Passkey sign-in stands in for the admin code by design. Checked: registration and
  sign-in both require user verification (`app/passkeys.py` lines 60, 71, 79, 89). Challenges live in process memory
  (`_pending`): fine for one API process, move to Redis before running several.
- **R7 (Low)** ETH sell confirmation timeout leaves the position open and a later sell may be attempted (gas only;
  balance bounds it). Solana unknown buy outcomes rely on the wallet reconciliation.
- **R8 (Low)** Telegram assistant reads token names written by anyone (prompt injection). It is owner-only and has
  read-only tools, so the impact is a misleading answer.
- **R9 (Low)** CSP allows inline scripts (Next.js without nonces).
- **R10 (Low)** Audit log is in the same database (not tamper-evident); alerts go to Telegram only.
- **R11 (Low)** `docker-compose.yml` falls back to the Postgres password `alpha` when `POSTGRES_PASSWORD` is unset
  (no port is published).
- **R12 (Low)** Sessions last 14 days, are not bound to a device, and have no "sign out other devices" button besides
  changing the password.
- **Tooling** gitleaks and trivy are not installed; Semgrep was installed from PyPI but Windows Application Control
  blocks its binary on this machine. Coverage: bandit (Python SAST), pip-audit, npm audit, a regex secret scan of
  the whole git history, and the CI workflow (which runs pip-audit, bandit and npm audit on Linux).
