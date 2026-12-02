# Sirb security architecture

## Components
- **nginx** (host): TLS (certbot), security headers, `limit_req` on sign-in/money paths (10 r/min) and on `/api/`
  (20 r/s), `limit_conn` 20 WebSockets per IP, `X-Real-IP` set from the TCP peer, `X-Forwarded-For` overwritten.
- **dashboard** (Next.js, container): CSP and hardening headers from `next.config.ts`; provider URLs filtered by
  `safeUrl`; never renders HTML from data.
- **api** (FastAPI, container): users, sessions, admin API, withdrawals, key export. Middleware adds `no-store` to
  every `/api/me*` and `/api/live*` answer. Request bodies derive from `app.risk.StrictIn` (no NaN/Infinity).
- **worker** (container): scanner, copy engine (`LiveTrader`), curve bots, price orders, ETH trader. The only
  process that signs trades. Holds the `lease:live-trader` / `lease:eth-trader` row while trading.
- **Postgres / Redis**: compose network only, no published ports.

## Authentication
- Passwords: scrypt (N=2^14, r=8, p=1), constant work for unknown emails, min 10 chars.
- Sessions: 32-byte random token, only its SHA-256 stored (`user_sessions`), cookie `alpha_session`
  (`HttpOnly`, `Secure`, `SameSite=Strict`, 14 days). Password change/reset ends all sessions.
- Two-step codes: RFC 6238 TOTP, ±30 s, each step usable once (`consume_totp_step`: conditional UPDATE, committed
  before the action). Required for withdrawals and key export.
- Passkeys (WebAuthn) for sign-in.
- Password reset: single-use token (atomic UPDATE ... RETURNING), 60 min, locks withdrawals and key export 24 h.
- Admin: same login with `role=admin`; legacy shared password only until an admin login exists.

## Attempt limits (`app/users.py`)
Keys: `ip:<ip>`, `em:<email>`, `cf:<user>` (password confirmations), `totp:<user>`, `coupon:*`, `reg:<ip>`, `fg:<ip>`,
`rs:<ip>`, `pk:<ip>`, `adm:<ip>`. 8 failures per 15 min. Stored in Redis (`rl:<key>`) when `REDIS_URL` is set, shared
by all processes; Redis unreachable → 503 (fail closed). Client IP from `X-Real-IP` only when the peer is in
`TRUSTED_PROXIES`.

## Authorization
- `/api/me/*`: the session's user; every query scoped by `user.id` or the user's own account name (positions,
  passkeys, bills, withdrawals). Users never see leaders.
- `/api/live/*`: admin session (`check_password` dependency on every route except `admin/status` and `admin/setup`).
- WebSocket `/ws/live-signals`: public market signals only.
- Telegram: owner actions need the owner chat and, in a group, an owner sender id; linked users get read-only
  summaries of their own account.

## Money paths
```
API request ─StrictIn─> limits/caps (check_limits, "allow only if inside")
CopyEngine/curve/orders ─> _skip_reason / _curve_skip (fail closed on bad limits)
              ─> JupiterExecutor.buy/sell ─> risk.check_buy / check_sell ─> build ─> sign ─> send ─> confirm
Withdrawal ─> password + TOTP (spent) ─> 24 h lock check ─> settle in-flight rows ─> amount within balance - reserve
           ─> Withdrawal row (pending, unique in-flight) ─> sign_transfer (risk.check_transfer)
           ─> store signature + last valid height ─> broadcast ─> confirmed | failed | unknown
ETH trader ─> security verdict known ─> price sanity ─> risk.check_buy ─> route ─> build
           ─> router allowlist + exact value + gas bounds ─> sign ─> Flashbots
```
Idempotency: leader trades and ETH signals are cursor-committed **before** their swap (at most once); manual sells
clear their flag before selling (existing). Withdrawals: one in flight per account, settled from the chain before
the next. Cross-process: DB lease for traders, partial unique index for withdrawals.

## Solana transaction check (`app/tx_guard.py`)
Every swap transaction built outside our code (Jupiter `swap/v1/swap`, PumpPortal `trade-local`) and our own
pump.fun transactions are decoded and checked against a `TxExpect` (side, coin, max input, source) **before signing**
and the exact outgoing transaction **again before broadcast**. Unknown program, extra signer, foreign fee payer,
unresolvable lookup table, SOL transfer other than wrap / tip / PumpPortal fee within caps, any token instruction
other than SyncNative / closing our own wrapped SOL, token accounts created for others, priority fee over cap, swap
for another wallet / coin / account, amount over what we asked, zero minimum output, Jupiter platform fee: refused.
Then Jupiter swaps are simulated and the SOL/token deltas checked (PumpPortal and local ones already were). Missing
expectation or failed check = nothing signed or sent. Fixtures: `backend/tests/fixtures/solana_tx/recorded.json`.

## Admin second factor
`UserSession.mfa` is set when the sign-in used a two-step code or a passkey (and when 2FA is turned on from that
session). With `ADMIN_REQUIRE_2FA=true`, `/api/live/*` (except `admin/status`, `admin/setup`, `admin/me`) needs an admin
session with `mfa`. Recovery: `python -m app.admin_tools reset-2fa <email>` (shell access is the root of trust).

## Withdrawal allowlist
Optional per user (`users.withdraw_allowlist_on`, table `withdraw_addresses`). Changes need password + TOTP; new
addresses wait `WITHDRAW_ADDRESS_COOLDOWN_HOURS`; switching it off locks withdrawals `WITHDRAW_LOCK_HOURS`; changes are
audited and notified; a row lock on the user serializes them; unique (user, address).

## Money
Blockchain amounts are integers in base units (lamports, raw token units, wei). `app/money.py` converts exactly
(Decimal). Bills are whole cents, half-up. Existing USD columns are still `Float`.
Migration plan (not executed, needs approval; backward compatible):
1. Add nullable `Numeric(20, 6)` shadow columns next to each USD `Float` column (`live_positions.cost_usd_n`, …,
   `bills.total_usd_n`, …) — additive, `init_db` adds nullable columns on start.
2. Backfill in batches: `UPDATE … SET x_n = ROUND(x::numeric, 6) WHERE x_n IS NULL` (Postgres), verify counts and sums.
3. Dual-write: the ORM writes both; reads keep the Float.
4. Switch reads to the Numeric columns behind a setting; compare reports for a week.
5. Only then (separate approval) drop or rename the Float columns. Rollback at any step = stop reading the shadows.

## Keys and secrets
- Trading keys in `backend/.env` (env accounts) or Fernet-encrypted in the DB (page-made accounts); a dry-run account
  never receives its key. Export: once, password + TOTP, not during the reset lock, operator notified, `no-store`.
- No secret is logged; 422 errors no longer echo request bodies.

## Configuration (security-relevant)
| Variable | Default | Meaning |
|----------|---------|---------|
| `REDIS_URL` | compose: `redis://redis:6379/0` | Shared attempt counters (required in production) |
| `RATE_LIMIT_FAIL_CLOSED` | `true` | Redis down → 503 instead of unlimited attempts |
| `TRUSTED_PROXIES` | loopback + RFC 1918 | Who may set `X-Real-IP` |
| `RISK_MAX_TRADE_USD` | `100000` | Hard ceiling per buy |
| `RISK_MAX_SLIPPAGE_BPS` | `9900` | Hard slippage ceiling |
| `RISK_MAX_WITHDRAW_SOL` | `100000` | Hard ceiling per withdrawal |
| `TELEGRAM_OWNER_USER_IDS` | `[]` | Owner user ids allowed to act in a group owner chat (JSON list) |
| `ETH_ROUTER_ALLOWLIST` | KyberSwap router | Contracts the ETH trader may call / approve |
| `ETH_USD_SANE_MIN` / `MAX` | 200 / 100000 | Accepted ETH price range |
| `ETH_REQUIRE_KNOWN_SECURITY` | `true` | No buy without a honeypot verdict |
| `ADMIN_REQUIRE_2FA` | `true` | Admin endpoints need a session signed in with a code or passkey |
| `LIVE_TX_MAX_PRIORITY_FEE_SOL` | `0.01` | Max priority fee a built swap may set (also ≥ 2× the configured fees) |
| `LIVE_TX_MAX_ATA_CREATES` | `4` | Token accounts (ours) a swap may create |
| `LIVE_TX_EXTRA_PROGRAMS` | `[]` | Extra top-level programs to allow (unchecked: use with care) |
| `LIVE_TX_SIMULATE_JUPITER` | `true` | Simulate Jupiter swaps and check balance changes |
| `PUMPPORTAL_FEE_MAX_PCT` | `1.0` | Cap on PumpPortal's fee transfer (0.5% today) |
| `LIVE_KEY_ENCRYPTION_KEYS` / `LIVE_KEY_ENCRYPTION_KEY_ID` | `{}` / `v1` | Versioned encryption keys / the one new secrets use |
| `WITHDRAW_ADDRESS_COOLDOWN_HOURS` | `24` | Wait before a new allowlisted address works |
| `WITHDRAW_MAX_ADDRESSES` | `20` | Allowlist size |
| `RISK_SOL_USD_MIN` / `MAX` | 5 / 10000 | Sane SOL price range for billing transfers |
| `AUTH_COOKIE_SECURE` | `true` | Keep true in production |
| `WITHDRAW_LOCK_HOURS` | `24` | Lock after password / 2FA reset |
