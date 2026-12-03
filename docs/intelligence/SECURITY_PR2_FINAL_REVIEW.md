# PR #2 (`development-v2` @ 373dc0d) — final security review (Phase 10)

Not merged, not modified. Evidence: code read on a `git archive` copy, plus a probe run against the recorded
fixtures in `tests/test_tx_guard.py` (the probe was not committed).

## Verdict: H1 fixed on `development-v2` in b662b73 (PR #2 updated, not merged)

The merge still needs the owner's separate approval. M1–M3 and L1–L3 remain open; none of them is critical or high.

**H1 fix (b662b73):**
- **Jupiter:** the route's on-chain minimum (`quoted_out × (1 − slippage)`) must reach the quote's `otherAmountThreshold`.
- **pump.fun:** the trade must use the coin's own bonding curve.
- **PumpSwap:** the trade must use the coin's canonical pool (a PDA). This was checked against all 10 recorded fixtures.
- **Provider-built sells:** a sell without an expected minimum is refused before signing. PumpPortal sells: our own estimate × (1 − slippage) × 0.9.
- **Simulation:** the buy (tokens) and sell (lamports) minimums are checked.
- **Tests:** `test_tx_guard_h1.py` (19). Full local suite: 507 passed.
- **Residual:** a quote API that returns a bad quote together with a matching transaction still passes. Catching that needs an independent price check (follow-up).

### Original verdict: NO-GO for merge until finding H1 is fixed

### H1 — HIGH: the minimum output is not bound to the quote (guard and simulation both accept ~0 output)
- `app/tx_guard.py` `_check_jupiter`: checks only that `quoted_out > 0` and `slip <= max_slippage_bps`.
  The route's `quoted_out_amount` is never compared with the quote we fetched (`q["outAmount"]`).
- `_check_pump`: a buy requires `tokens out > 0`, and a sell requires `min SOL out > 0`.
- `app/live.py` `_simulate_check`:
  - A buy passes if it brings any tokens at all.
  - A sell passes unless SOL drops by more than the fees, so a sell that returns about 0 SOL passes.
- Probe results against the recorded fixtures:

  | Patched transaction | Result |
  |---|---|
  | `jup_sell_Gma2G6` with `quoted_out = 1` | **ACCEPTED** |
  | `jup_buy_Gma2G6` with `quoted_out = 1` | **ACCEPTED** |
  | `pp_buy_Gma2G6` (PumpSwap) with `tokens_out = 1` | **ACCEPTED** |
  | `pp_sell_Gma2G6` with `min_out = 1` | refused, but only by accident: the fee cap is derived from `min_out` |

- Existing tests only cover a minimum output of zero (`test_pumpswap_sell_without_minimum_output`).
- **Impact:** under the exact threat R1/SEC-22 addresses (a compromised or spoofed Jupiter or PumpPortal answer), a
  trade can be routed so that we receive almost nothing. The loss per trade is bounded by the buy size or the
  position size.

### M1 — dry-run canary never exercises the Jupiter guard
`live.py` buy (around lines 1549–1552) and sell (around lines 1646–1656) return a dry `Fill` before `/swap` is built
or `_guard` runs. The tracker's "watch refused before signing in the dry-run canary" therefore cannot fire for
Jupiter.

### M2 — `LIVE_TX_EXTRA_PROGRAMS` is allowed unchecked
`tx_guard.validate`. The default is empty.

### M3 — only Jupiter `route` is decoded
A `shared_accounts_route` or newer instruction is refused (fail-closed). That is an availability risk, not a funds
risk.

### L1 — Redis is shared without ACLs
The API's `rl:*` login-limit keys and the research streams live in one Redis. A compromised research worker could
clear the login counters.

### L2 — fail-closed only applies when Redis is configured
Fail-closed needs `REDIS_URL`. Without it the limiter falls back to per-process memory (`users.py` `too_many`).

### L3 — loose hard ceilings
`risk_max_slippage_bps` 9,900 and `risk_max_trade_usd` 100,000. They catch NaN and typos only.

## Verified sound (code read)
- **Withdrawals:** intent row, then the signature is stored before the broadcast. An unknown outcome is settled on
  chain and never resent. The partial unique index allows one in flight per account. Password, MFA, allowlist and
  cooldown are all enforced (`api/me.py` `withdraw`, `_settle_withdrawals`).
- **Admin access:** an admin session requires MFA (`api/live.py` `check_password`). The legacy password works only
  before an admin exists.
- **Guard placement:** `_guard` runs before signing on every live path (`_send`, `_sign_direct`, the local
  transaction path) and again in `_send_tx` before the broadcast.
- **Lookup tables:** an unresolved table or an out-of-range index is refused. The cache is append-only-safe.
- **Risk checks:** `check_buy`, `check_sell` and `check_transfer` sit before building on every path.
- **Key isolation:** the research worker refuses any key (`worker_env`, tests in `test_research_security.py`).

## Remediation plan (needs owner approval to change `development-v2`)
1. Add `min_out` to `TxExpect`, so the minimum output is bound to the quote:
   - **Jupiter:** require `quoted_out ≥ q.outAmount × (1 − 1 %)` and `slip ≤ requested bps`, so the on-chain
     minimum ≥ our threshold.
   - **pump / PumpSwap:** compute the expected output from the curve or pool reserves we read, and require
     `min_out ≥ expected × (1 − slippage)`.
2. Simulation: a buy must bring at least `min_out` tokens, and a sell at least `min_out − fees` lamports.
3. Tests: a 1-unit or low `quoted_out` / `min_out` is refused, for every source.
4. Dry mode builds the swap (no signature) and runs `_guard`, logging the verdict.
5. Refuse a live start when `LIVE_TX_EXTRA_PROGRAMS` is non-empty without an explicit acknowledgement flag.
6. Redis ACL users for the API and research (or a separate research Redis).
