# V1 versus Alpha V2: live-market shadow paper portfolios

Status: **implemented on `feature/v1v2-paper-shadow`, not deployed**. Research only.

There is no wallet, key, signer, transaction or quote-to-swap call anywhere in this path. A "position" is a row in a
report.

## What it is

Two virtual portfolios replay, on observed prices, the signals each system produced live:

| Arm | Signals | Exits |
|---|---|---|
| **A** `A_v1` | V1's own signals (`intel_signal_events` `v1_baseline`, signalled) | primary |
| **B** `B_v2` | Alpha V2 shadow candidates (`shadow:alpha_v2`, signalled = `SHADOW_ENTRY_CANDIDATE` episodes) | primary |
| B′ `B_v2_exit` (secondary) | the same V2 signals | V2-specific exit policy, reported separately and never part of the primary comparison |

**Identical conditions for A and B:**

- Solana only;
- $1,000 virtual capital, $50 per position, 5 concurrent positions at most ($250 exposure);
- the same exits: TP +50 %, SL −20 %, 24 h max hold;
- the same execution model (below);
- the same seed.

**Frozen rules:** `app/intel/paper_compare.py` `EXPERIMENT` (id `v1v2-paper-001`) holds every rule, label and evidence
threshold. Its hash is in every report. Changing a rule makes a new experiment; the rules are fixed before collection
starts.

**Engine:** the existing deterministic simulator (`app/intel/backtest.py`), run forward over the research database.

## Execution realism and bias controls

| Risk | Control |
|---|---|
| Look-ahead (signal time) | A V2 signal counts from when its evaluation was stored (`Av2Evaluation.available_at`), not the pass time it is stamped with. The event is moved there and earlier prices are dropped. |
| Look-ahead (report time) | A report computed at time T never sees a price after T. A position whose exit would fall later stays **open**, is marked at the last price known at T (unrealized), and is not yet labelled. |
| Entry latency | The fill is the first observed price at or after availability + 2 s latency + 3 s entry delay, within 5 min. Otherwise `no_fill_price`. |
| Liquidity, impact, slippage | Fill ≤ 2 % of pool liquidity (partial fills are reported). Impact = 2 × size / liquidity per side. 100 bps slippage. |
| Fees | 25 bps DEX fee per side; network + priority fee per transaction, paid on failed transactions too. |
| Failed or unavailable quotes | 3 % seeded failed transactions. A failed exit retries at the next tick. Read-only quotes are **off** (`intel_quotes_enabled`), so execution feasibility is an *estimate* and labelled so (`execution_basis`). |
| Exit liquidity, untradeable tokens | A vanished pair closes at 0 (`dead_token`). No price after the signal means it cannot fill, and that counts as a false positive. |
| Survivorship | Every signal in the window is loaded whatever happened to the token. |
| Missing features | An engine without data is `unavailable` / `warming_up` (measured missing rate per engine). Nothing is filled in. |

**Outcome labels (frozen):**

- **TP:** filled and net PnL > 0.
- **FP:** filled and net PnL ≤ 0, or untradeable (`no_fill_price`).
- **Not labelled:**
  - portfolio-limit skips and failed entry transactions;
  - open positions, until they close.

## Report (`python -m app.intel.cli paper-compare`)

**Per arm:**

- signals; trades opened, closed and open; failed transactions; skips by reason;
- win rate (Wilson CI); net PnL; realized and unrealized; return on $1,000;
- profit factor; expectancy; mean net % (bootstrap CI);
- max drawdown ($ and %); equity curve;
- entry latency and availability lag (p50 / p95); MFE / MAE;
- false-positive rate (Wilson CI);
- by score bucket and by market regime (the point-in-time `Av2Regime`; `UNAVAILABLE` when none was known yet);
- exit reasons, ambiguous bars, partial fills;
- effective sample size.

**Candidates:**

- V1 observations by stage and the top rejection reasons;
- V2 evaluations by decision.

**Comparison:**

- **Matched opportunities:** tokens both systems accepted within 2 h of each other, with the paired net difference and V2's lead time.
- **Discovery coverage:** tokens only V1 found, only V2 found, or both.
- **Data completeness:** signals without a price path, without features, V2 signals without an availability time, look-ahead-blocked snapshots.
- **Engines:** the measured missing rate and state of Smart Money V2, Early Discovery, Entry Timing, risk, liquidity/execution, market regime and Alpha Scoring V2.

**Verdict rule** (no claim on small samples):

- Below 330 independent outcomes per arm (Phase 9 sample-size review) or 7 days, the verdict is
  `insufficient evidence`.
- Independence counts tokens, not trades: ESS = n / (1 + (m − 1) × ICC). When the ICC can't be estimated, the
  distinct-token count is the floor.
- Above the threshold, it reports the 95 % cluster-bootstrap CI (resampling tokens) of B − A mean net return per trade.
  It says "above" or "below" only when the CI excludes 0.
- No report calls V2 "superior".

**Daily report:** `paper-compare --markdown` (a fixed template). The JSON includes the trade rows with `--trades`.

## Why V2 needs BALANCED inputs: the `balanced_v2` profile

Alpha V2's market phase and entry timing need evidence beyond price:

- Smart Money flow;
- 5-minute trade-stream microstructure from Early Discovery: buyer growth, imbalance, persistence, volume acceleration.

**Measured on the engine's own test fixture:** with the Smart Money score removed, the same token moves from
`SHADOW_ENTRY_CANDIDATE` to `WATCH`. The phase becomes `UNKNOWN`, and entry timing becomes `INSUFFICIENT_DATA`.

A MINIMAL-plus-V2 profile would therefore produce almost no candidates. **It would not be a genuine V2 test, so it is
not offered.**

**`balanced_v2`:** BALANCED plus a bounded Alpha V2, with no backtests.

- 15 tokens per 5-minute pass, 5 % sampling of non-candidates, 3 days for unlinked evaluations.
- Execution feasibility sized for a $50 position (0.25 SOL).
- Storage is paid for by shorter retention, never by looser guard thresholds: snapshots and tick bars are kept 3 days
  (BALANCED keeps 5 and 7).
- The guard is unchanged:
  - Alpha V2 is priority 6, so SHED stops it first;
  - every research flag is still decided by the profile;
  - quotes and RPC sync stay off.

**Storage (estimates):**

| Item | BALANCED | `balanced_v2` |
|---|---|---|
| Candidate snapshots | 0.91 GB (5 d) | 0.55 GB (3 d) |
| Tick bars | 0.35 GB (7 d) | 0.15 GB (3 d) |
| Alpha V2: unlinked evaluations (15 × 288 passes × 18.1 KB × 3 d) | — | ≤ 0.24 GB |
| Alpha V2: linked evaluations (kept with their signals for 120 d; 5 % sampling, estimate) | — | about 0.26 GB |
| Everything else (signals, outcomes, raw ticks, Smart Money, early, WAL, logs) | 1.52 GB | 1.52 GB |
| **+ 20 % bloat** | **3.3 GB (67 %)** | **about 3.25 GB (65 %)**, below SHED (70 %) |

Smart Money and early-discovery sizes are unmeasured estimates (as in SINGLE_VPS_RESOURCE_BUDGET.md). They get
replaced by measurements at Stage F.

**CPU:** the worker profile `balanced` (0.5 core in-process, nice 10), inside the unchanged 0.75 vCPU / 1,280 MB slice.
The report is a CLI run on demand: a few seconds of CPU for thousands of events.

## Data gaps that block a genuine V2

1. **Smart Money V2 has no input in the isolated research stack.**
   - It reads production's tracker tables (`wallet_trades`, `smart_wallets`), which don't exist in the research
     database.
   - RPC sync is off: it would need a provider and a budget approval.
   - Until one of the two below exists, the smart-money dimension measures as `unavailable`.
   - That's why `balanced_v2` is labelled **partial** (`PARTIAL_PROFILES`).
   - **Fix implemented on this branch, off by default: the tracker-trade hand-over** (below). It's a production
     change, released with or after the Stage D publisher release. The alternative stays a bounded, approved RPC sync.
2. **Early Discovery needs the discovery tap.** This is the Stage F production change (`INTEL_DISCOVERY_ENABLED=true`).
3. **Capture needs the hand-over** (Stage D). Without it there is neither a V1 nor a V2 signal in the research database.

## Tracker-trade hand-over (gap 1)

**Flow:** scanner `TradeForwarder` (`app/intel/remote.py`) → production stream `sirb:intel:trades` → relay → research
stream → `ResearchWorker.handle_trades` → Smart Money V2 (`intel_sm_wallets`, `intel_sm_wallet_txs`).

**Production side** (`INTEL_TRADES_HANDOVER_ENABLED`, default **false**):

- Every 30 s (`INTEL_BUS_TRADES_SECONDS`) one primary-key range read: `wallet_trades.id > cursor`, at most 200 rows
  (`INTEL_BUS_TRADES_BATCH`), 5 batches at most per pass. Read-only, on research's own small pool, never the scanner's
  connections. Publishing is the usual deque append; a full stream drops and counts, and the worker records the gap.
- **Sirb's own trading wallets** (`trading_accounts.pubkey`, refreshed every 10 min) are removed before anything is
  published, and counted (`excluded_own`). The research side removes them again.
- Only these columns leave production: id, chain, wallet, token, tx hash, amount, USD value, price, liquidity, side,
  kind, block time, detection time, plus the tracked wallet's source (`manual` / `auto` / …). **No wallet labels, no
  PnL, no Telegram state.**
- The cursor is in memory. After a restart the last 6 h (`INTEL_BUS_TRADES_BACKFILL_HOURS`) are sent again; the
  research side ignores duplicates (unique movement keys).
- A failure is logged and counted; it never reaches the scanner loop.
- The production Redis ACL already covers `sirb:intel:*`: no ACL change.

**Research side:**

- The relay copies `trades` like the other streams (backlog 200, `INTEL_RELAY_MAX_BACKLOG_TRADES`). The research
  guard counts it in the queue depth.
- The worker consumes it only when `intel_sm_enabled` and the guard allows `smart_money` (priority 4). Under SHED the
  entries wait in the bounded stream; anything lost becomes a recorded gap.
- The import is the same adapter as the in-database import (`import_trade_rows`): approximate movements, flagged
  `tracker_float_amount` / `priced_at_detection`, wallets registered as `v1_<source>`, outcome-conditioned
  (forward-only evidence). It writes only Smart Money V2's tables, never `wallet_trades`.
- A row missing a required field is dropped, never filled in.

**Load:** the V1 tracker writes tens to a few hundred rows an hour; one indexed range read every 30 s costs far less
than the capture hand-over. It still counts toward the Stage D ≤ 5 % scanner gate and is measured there, unchanged.

**Tests:** `backend/tests/test_trades_handover.py`:

- own wallets and labels never published; the batch bound; the backfill window;
- a failure never reaches the scanner; off by default;
- end to end through the relay, with idempotent re-sends;
- the guard holding the stream under SHED; no fill-in; no trading imports.

## Warm-up per engine

| Engine | Needs | Warm-up |
|---|---|---|
| Alpha Scoring V2, gates, risk, liquidity/execution (estimate) | capture | first pass |
| Entry Timing | 120 min of captures, plus microstructure from early discovery | hours |
| Market regime | V1 capture buckets; launches and survival over 24 h; SOL/USD (from Smart Money's SOL series) | about 24 h |
| Early Discovery, Anti-Manipulation | the discovery tap (Stage F) | hours (deployer reputation: days) |
| Smart Money V2, Wallet Clustering | tracker-trade hand-over (once released) or RPC sync (gap 1) | days to weeks of wallet history |

## Order of approvals

Each approval is separate.

1. **Stage A** accepted. The swap gate failed at 169 MB/day; the owner decides whether to accept that or investigate.
2. **Stage B:** host telemetry exporter (read-only production probes).
3. **Stage C:** MINIMAL without inflow; drills on the real host.
4. **Research code update:** rebuild the research image from this branch. Research only; no production change.
5. **Stage D:** production hand-over (publisher release). This is the first production change.
   - Its gate is scanner p95 ≤ 5 % worse over 7 days, unchanged.
   - The CI pre-check of that gate is not robust (per-block 6–10 %). It must be resolved, or the owner must accept the
     real-host 7-day measurement with automatic rollback as the evidence. **The 5 % threshold itself does not change.**
6. **Tracker-trade hand-over** (gap 1): implemented here, off by default. Review, then release with or after
   Stage D by setting `INTEL_TRADES_HANDOVER_ENABLED=true` in production (a production change, its own approval).
7. **Stage E:** 14 days of MINIMAL observation.
8. **Stage F:** discovery tap (production change).
   - **Proposal:** run F with `balanced_v2` instead of BALANCED. It's bounded below SHED, and the guard sheds V2 first.
   - This is the moment the experiment clock starts: rules hash recorded, daily reports begin.
9. **First 7-day report:** descriptive only. The experiment continues until the evidence threshold is met.

**Calendar:** at least 1 + 1 + 7 + 14 days before V2 signals exist, plus the Smart Money warm-up. Only the owner can
shorten this: by overlapping E with F, or by accepting gap 1's interim state. No gate threshold changes in either case.

## Dashboard

**The existing `/research` pages (`AlphaV2Research`, `ResearchView`) can't show research-stack data.**

- They read the intel tables through **production's** API and database.
- In the single-VPS design, research data is in the research database, which production can't reach by design.
- Connecting the two would break the isolation gates.

**Ready now:** the CLI's JSON and Markdown reports, run inside the research worker container:

```
docker compose -p sirb-research … exec intel-worker python -m app.intel.cli paper-compare --days 7 --markdown
```

**Proposal (not implemented):** the research worker writes the daily JSON to its telemetry volume. A read-only,
static page renders it, with no route from production to the research database. That needs its own approval.

## Tests

`backend/tests/test_v1v2_paper.py` covers:

- identical arms and frozen hash;
- V2 availability (no fill before the evaluation existed);
- no price after the report time;
- labels, the 5-position cap, open positions;
- MFE / MAE;
- matched opportunities and coverage;
- no claim on small samples;
- effective sample size;
- point-in-time regimes;
- measured engine states;
- the `balanced_v2` guard and its settings;
- preflight;
- no import path to trading code;
- an end-to-end report over a database populated by the real Alpha V2 engine, which also checks that the report
  writes nothing.
