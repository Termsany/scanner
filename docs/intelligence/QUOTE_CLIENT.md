# Read-only quote client (Phase 9)

`app/intel/quotes.py`. EXPERIMENTAL. Off by default (`INTEL_QUOTES_ENABLED=false`). Only the research worker uses it.

## What it does

For a research-sized position (`execution.position_sol`, 0.5 SOL in the priors) it asks Jupiter's keyless public
endpoint `GET https://lite-api.jup.ag/swap/v1/quote` for:

1. the **entry**: SOL → token, `amount` = position in lamports;
2. if a route exists, the **exit**: token → SOL for exactly the entry's `outAmount`.

From those it records price impact (entry and exit), route labels and hops, pool fees paid in the input mint,
the slippage allowance and the **round-trip cost** = 1 − SOL back / SOL in. Optional `sizes` add entry-only quotes
at other sizes (sensitivity), each taking its own budget slot.

## What it can never do

* No key, no wallet, no signer, no transaction code. It never calls `/swap` (transaction building) and never talks
  to an RPC. Enforced by `test_quote_module_has_no_signing_sending_or_key_path` and
  `test_quote_client_and_alpha_engine_load_no_trading_or_signing_module`.
* It does not read `JUPITER_API_KEY`; the worker environment refuses keys (`app.intel.worker_env`).

## Limits

| Limit | Default | Setting |
|---|---|---|
| Requests per minute (shared Redis budget `jupiter_quote`) | 6 | `INTEL_QUOTES_PER_MINUTE` |
| Tokens quoted per Alpha V2 pass | 5 | `INTEL_QUOTES_PER_PASS` |
| Timeout per request | 4 s | `INTEL_QUOTES_TIMEOUT_S` |
| Retries (timeouts and 5xx only) | 1 | code |
| Cache per (token, size) | 20 s (OK and NO_ROUTE only) | code |
| Concurrent identical requests | de-duplicated | code |
| Circuit breaker | opens at once on 429, after 3 other failures; 600 s cool-down | code |

Each quoted token costs 2 requests (entry + exit), so 5 tokens per 5-minute pass = 10 requests per pass, about
2 per minute on average, below the 6-per-minute budget.

## States (never guessed)

`OK`, `NO_ROUTE` (the provider answered: no route), `UNAVAILABLE` (timeout, error, malformed answer, 429),
`BUDGET` (no slot), `BREAKER_OPEN`, `UNSUPPORTED_CHAIN` (EVM: no keyless executable quote provider),
`DISABLED`. A chart price is never used in place of a quote.

## How execution feasibility uses it (`ex-1.1.0-exp`, config `av2-prior-2`)

* A quote fetched during a live pass is stamped a few seconds after the pass's floored `as_of`. `av2-prior-2`
  accepts it up to `quote_max_lead_s` (120 s) after `as_of`, **for impact, route and fees only**, and records the
  lead (`quote_lead_s`). `av2-prior-1` keeps the strict rule (nothing after `as_of`) so old evaluations reproduce.
* Basis `quote`: round trip = quoted round trip + 2 × network fee + taxes + entry-delay slippage (the quote already
  contains both impacts and the pools' fees).
* `NO_ROUTE` or (with `require_exit_route`) no exit route → **INFEASIBLE** with the reason.
* Any other state → falls back to curve reserves, then reported liquidity (marked lower-confidence).

## Risks and open points

* **Shared IP with the live trader.** Research and the live trader call the same provider from the same host. The
  research budget (6/min) is well below Jupiter's public limit and the breaker stops research at the first 429, but
  the two limiters are separate. Before enabling quotes in production, run Stage D (OPERATIONAL_READINESS.md) and
  watch the live trader's Jupiter 429 count; if it rises at all, disable quotes.
* **Egress.** The worker container has no egress restriction in compose today. If staging adds one (recommended),
  allow `lite-api.jup.ag:443` only.
* Quotes describe one moment; they are not fills. Every result stays `estimated: true, confirmed: false`.
