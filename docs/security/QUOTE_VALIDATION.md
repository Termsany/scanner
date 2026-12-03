# Independent quote validation (H1 follow-up, defence in depth)

Branch `security/quote-validation`, built on `development-v2` @ b662b73 (the H1 fix). It is **separate from
PR #2**: neither merged nor deployed.

## The gap it closes

H1 binds the built swap to the quote we evaluated. That does not help if the quote itself is wrong. A
compromised or broken aggregator API could return a bad `outAmount` / `otherAmountThreshold`, together with a
transaction that honours exactly that bad minimum. The transaction guard would then accept it.

## Design (`backend/app/quote_check.py`)

Before a Jupiter swap is built, `JupiterExecutor._send` compares the quote with prices that do **not** come from
Jupiter:

| Source | Kind | Trust |
|---|---|---|
| The coin's own pump.fun curve or canonical PumpSwap pool, read over **our** RPC (`pool_prices.PoolPrices.resolve`) | reserves | Executable math. Our size is priced with the pool's constant-product formula and fee, so price impact is included. |
| DexScreener `tokens/v1` (deepest SOL pair) | index | A chart price, **never treated as executable**. It is used only together with its liquidity, as a virtual pool of that depth. |
| GeckoTerminal (deepest SOL pool) | index | As above. Only under the server-wide GeckoTerminal budget (`GeckoBudget`), which is the same IP quota as the scanner. Off unless that budget is wired. |
| Jupiter's price API | — | Same origin as the quote. **Never counted.** |

Rules (`assess`, pure). Each refusal carries its reason.

1. **Freshness:** references older than `LIVE_QUOTE_CHECK_MAX_REF_AGE_S` (30 s), or future-dated, are dropped.
2. **Confidence:** malformed references (NaN, inf, ≤ 0) are dropped. Index references thinner than
   `LIVE_QUOTE_CHECK_MIN_LIQUIDITY_SOL` (5 SOL) are not evidence.
3. **Independence:** the check needs either the coin's on-chain reserves, or index prices from **two different
   providers**. One provider is never enough, and two answers from one provider count as one.
   - Otherwise: refused, fail closed.
4. **Stale or manipulated references:** if the references disagree by more than
   `LIVE_QUOTE_CHECK_REF_DISAGREE_BPS` (20 %), one of them is wrong, and the trade is refused.
5. **Size:** a trade above `LIVE_QUOTE_CHECK_MAX_LIQUIDITY_SHARE` (20 %) of an index reference's quote-side depth
   is refused.
6. **Deviation:** the quote's output is compared with the median size-aware estimate.
   - **Too low:** more than `..._BUY_MAX_DEV_BPS` (entry, 15 %) or `..._SELL_MAX_DEV_BPS` (exit, 25 %) below it.
     Entry and exit have separate limits, because being stuck in a falling coin also costs money.
   - **Too high:** more than `..._MAX_OVER_BPS` (50 %) above it. That means a stale reference or a wrong quote.
7. **Provider budget:** each provider gets at most `LIVE_QUOTE_CHECK_BUDGET_PER_MINUTE` calls per rolling minute,
   plus a timeout of `LIVE_QUOTE_CHECK_TIMEOUT_S` (3 s). Over budget, timed out or failing, a provider is simply
   missing evidence, and rule 3 decides.

Also fixed on this branch: a quote **without `otherAmountThreshold`** is now refused before the swap is built.
Before, the H1 binding was silently skipped in that case.

## Modes (`LIVE_QUOTE_CHECK`)

- **`shadow` (default):**
  - the verdict is computed in the background and logged (`quote check shadow …`);
  - it never delays or blocks a trade;
  - the live worker starts the checker at boot.
- **`enforce`:**
  - a refusal stops the trade before the swap is built;
  - a checker that is not running also refuses (fail closed);
  - any value other than `off` / `shadow` enforces, so a typo never relaxes the check.
- **`off`:** the check is skipped.

**Why shadow first:** enforce can refuse exits, and leave a position open in a coin that is falling. The owner
should review a period of shadow verdicts before switching to enforce. Switching is a production configuration
change and needs approval.

## Not covered (follow-ups)

- PumpPortal-built **buys** are not price-checked here. They are exact-out on the coin's own curve, which H1
  enforces, so the risk is paying the spend limit for a small output. That limit is bounded by our slippage. A
  reserves check before `_buy_direct` would close the gap.
- **Dry mode** returns before `_send` (M1), so the check is not exercised by the dry-run canary.
- **Manipulated reserves:** an attacker who moves the pool's real reserves in the same block (a sandwich)
  moves the reference with it. The on-chain minimum output (H1) and the slippage cap are the bound for that case.

## Tests

`backend/tests/test_quote_check.py` (42 tests) runs the recorded Jupiter quotes (`jup_buy_Gma2G6`,
`jup_sell_Gma2G6`) against mocked providers. The provider answers are SYNTHETIC: they have the shape of the
public APIs, and their values are set to match the recorded quotes. They are not recorded from the live APIs.
Nothing touches the network, and nothing is signed or sent.
