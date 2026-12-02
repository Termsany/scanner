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
| `AUTH_COOKIE_SECURE` | `true` | Keep true in production |
| `WITHDRAW_LOCK_HOURS` | `24` | Lock after password / 2FA reset |
