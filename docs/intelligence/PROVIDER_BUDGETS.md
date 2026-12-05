# Provider budgets: the single-VPS research stack

Code: `backend/app/intel/provider_budget.py` (`ALLOCATIONS`, `Governor`, `CircuitBreaker`). Status: implemented
and tested; nothing deployed.

## The rule

The research stack runs on the production host, so it **shares the host's public IP**. Every provider below
counts requests per IP or per key. **A separate Redis does not mean a separate quota.** Production's own counters
live in production Redis (for example GeckoTerminal's `gecko:calls:*`), and the research stack cannot see them.

So research:

1. takes a **fixed, small slice** of each limit (at most 10 % of a known limit, and 0 where the limit is unknown);
2. **never waits** for quota: `Governor.acquire()` refuses at once (`QuotaRefused`), and the refusal is recorded
   as a gap;
3. **stops at the first sign of trouble**: a circuit breaker opens after 3 consecutive failures (a 429 counts
   double). It stays open for 60 s, doubling after every failed probe up to 15 min;
4. **never holds a production key** (`app.intel.worker_env` refuses to start with one).

Production always has priority. Research's slice is static and sized against the provider's limit, not against
production's measured use, because that use is not visible from the research stack.

## Allocations

| Provider | Limit per IP or key | Research allocation | Used by | Notes |
|---|---|---|---|---|
| DexScreener | 300 / min (token and pair endpoints) | **20 / min** (6.7 %) | outcomes (MINIMAL and up) | Batched, 30 addresses per call. Production's scanner, price alerts and live prices come first. |
| GeckoTerminal | 30 / min (public API, per IP) | **2 / min**, backtest workload only (EXTENDED) | candle backfill | Production's shared counter is not visible here, so the allocation is tiny. Off in MINIMAL and BALANCED. |
| Solana RPC (public mainnet) | 100 per 10 s per IP (≈ 600 / min) | **10 / min** | early discovery (`intel_discovery_rpc_per_minute` 5), Smart Money | Never the trading RPC (`LIVE_RPC_URL` is forbidden in research). Wallet sync (`INTEL_SM_SYNC_ENABLED`) is off in every profile. |
| Helius | production key | **0** | none | Research never holds the key. |
| Jupiter (lite, keyless) | 60 / min | **0** | Alpha V2 quotes | `INTEL_QUOTES_ENABLED` is off in every profile. Turning it on would be a separate owner decision. |
| PumpPortal | websocket connections per IP | **0** connections | none | Research gets the curve and graduation feed only through production's hand-over (relay). It never opens its own socket, which could cost production its subscription. |
| Birdeye | the scanner's discovery budget | **0** | none | Forbidden in research (`worker_env`). |
| Telegram, Resend, LLM | n/a | **0** | none | Research sends nothing to users. |

"Limit" is the provider's published limit where there is one. It is not something research tries to reach.

## Behaviour on limits

| Event | What research does | Recorded as |
|---|---|---|
| Allocation used up this minute | the request is not made; the batch is skipped | `provider_error` data-quality row (outcome tokens unpriced; a gap, never "not present") |
| 429 or timeout | backoff; breaker failure count +2 / +1 | `provider_error`; breaker trips in the worker status |
| Breaker open | no request until the half-open probe | refused count in `worker:status.providers` |
| Batch answer leaves a token out | one confirming ask; if that ask is refused or fails, **no row** is written | `outcome_unconfirmed_absent` |
| Quota use ≥ 80 % / 95 % / 100 % of the allocation | guard SHED / ESSENTIAL / PAUSE (`provider_quota_share`) | `guard_transition` |

## What is not covered

- **Production's actual use is not measured** from the research side. The allocations are static. If production
  ever runs near a provider's limit on its own, research's slice can still tip it over. Stage C reviews
  production's 429 rate from its logs before any research provider call is enabled; that review is the owner's.
- The public Solana RPC limits change without notice. The 10 / min allocation is deliberately far below them.
- `Governor` is wired into the outcome tracker (DexScreener). The early-discovery and Smart Money RPC paths keep
  their existing shared budgets (`intel_discovery_rpc_per_minute`, `intel_sm_rpc_scanner_reserve`), set by the
  profile. Smart Money sync stays off.
