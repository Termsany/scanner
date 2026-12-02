# Anti-manipulation intelligence (Phase 6, §11–14, §16–17)

Code: `app/intel/early/manipulation.py` (detector `mi-1.0.0`) and `app/intel/early/score.py` (risk
`mr-1.0.0-exp`). Table: `intel_ed_manipulation`. Research only. An indicator is **evidence with a confidence,
never a verdict of fraud**.

Every indicator records:

* kind
* `status`:
  - `observed`: the pattern itself is in the data, e.g. a buyer funded by the deployer on-chain;
  - `inferred`: a heuristic suspicion, e.g. synchronized timing;
* severity (low | medium | high)
* confidence
* coverage: the share of the window the data covered
* the observation time
* an explanation
* evidence (wallets, counts, ratios)
* the detector version

## Wash, self and circular trading (§12)

Swaps are grouped by **entity**: a cluster from Smart Money V2 as of the token's launch, otherwise the wallet.
For each entity:

1. The entity must trade both sides with **limited net exposure**: |buys − sells| / gross < 10 %, over at least
   4 trades.
2. It must also show **a second sign**:
   - repeated matching trade sizes (±1 %, at least 3);
   - very short holds (median ≤ 30 s, at least 3);
   - circular flow: inside one cluster, some wallets only buy while others only sell.
3. Labels: `circular_trading` (opposite sides by different wallets of one cluster); `self_trading` (one wallet,
   both sides, within 1 s); `wash_trading` otherwise. All are `inferred`.
4. `artificial_volume`: two entities make ≥ 60 % of the volume while at least 3 entities trade.

**False-positive guards:**

* **Frequency alone never flags.** A busy wallet that trades often, with real net exposure, is not flagged
  (`test_arbitrage_and_frequency_alone_are_not_wash_trading`).
* **Market making and arbitrage.** Wallets that Smart Money V2 labelled `market_maker`, `arbitrage_bot` or
  `mev_sandwich` (as of launch) are reported as market-making volume. They are not called wash.

**Organic volume** is estimated separately from observed gross volume:

* `organic_estimate` = gross − the matched round-trip volume of flagged entities − market-making volume.
* `organic_range` gives the uncertainty. Its low end removes *all* balanced round trips; its high end removes
  only the flagged ones.

## Bundled launches (§13)

Window: buys within 10 s of launch.

* **Observed:** early buyers funded by the deployer (on-chain funding edges known by then). Severity by count.
* **Inferred, medium:** at least 3 early buyers share funders.
* **Inferred, low:** at least 4 buys in the same second. Same-slot or same-second timing alone is **never** more
  than low.

Early supply concentration is measured by estimated independent entities (see below).

## Sniper and insider concentration (§14)

Supply shares come from observed swap token amounts, so they are approximate: transfers are not seen. All shares
are cluster-adjusted, so wallets in one cluster count once (`test_concentration_is_cluster_adjusted`).

* early-buyer supply share at 30 s, and now (the change over time)
* top entity and top-5 entity share
* developer-linked share
* coordinated selling: the largest number of early entities selling within 60 s of each other

| Indicator | Status | Threshold |
|---|---|---|
| `sniper_concentration` | observed | early buyers ≥ 20 % of supply |
| `holder_concentration` | observed | one entity ≥ 10 % |
| `developer_accumulation` | observed | ≥ 5 % |
| `coordinated_distribution` | inferred | ≥ 3 early entities selling together |

## Liquidity manipulation (§16)

* A `LIQUIDITY_REMOVED` within **10 minutes of graduation** is the curve → PumpSwap migration. It is counted as a
  migration and is not suspicious (`test_graduation_migration_is_not_a_liquidity_removal`).
* Other removals (inferred from DexScreener liquidity falling ≥ 50 % between readings) give
  `rapid_liquidity_removal`.
* Repeated add / remove cycles give `liquidity_cycling`.
* A curve SOL reserve falling ≥ 30 % within 60 s gives `liquidity_deterioration`. This one is observed: it comes
  from exact on-chain reserves, and it means heavy selling.
* Also reported: volume relative to liquidity.
* LP-holder concentration is **unavailable**: no open feed lists LP holders.
* Security-provider data (RugCheck / GoPlus LP lock, mint and freeze) stays in V1's hard-fail rules, which are not
  replaced. Per-launch security flags are not fed into deployer reputation: V1 keeps only the latest audit
  per token, and using it for an earlier launch would leak later information.

## Manipulation Risk Score (§17): experimental

Dimensions: wash trading, coordination, bundle, insider concentration, deployer, liquidity, distribution, plus
data uncertainty.

* A dimension is **known** (starting at 0) only when its detector had data. Otherwise it is **unknown**.
* Each indicator adds severity points (25 / 55 / 85), multiplied by its confidence, and by 0.8 if inferred. The
  dimension takes the largest value.
* `score = max(0.6 · max + 0.4 · mean of known dimensions, 0.5 · data uncertainty)`. Data uncertainty is the share
  of unknown dimensions, or the coverage loss when that is larger.
* So **unknown data raises the floor and is never read as safe.**
* `confidence` = known share × coverage. Each result also has evidence coverage, reason codes, and versioned
  thresholds (`THRESHOLDS`).

The risk score does not replace any V1 security hard-fail rule.

## Not covered (stated, not guessed)

* Holder lists, LP holders and token transfers: not in any open feed.
* Wallet-level swaps exist only for tokens PumpPortal streams. Elsewhere, the wash, bundle and concentration
  detectors return `available: false`, and the risk dimensions stay unknown.
