# Smart Money Intelligence V2 (experimental, shadow mode)

Status: research only. Off by default (`INTEL_SM_ENABLED=false`, `INTEL_SM_SYNC_ENABLED=false`). It never trades,
never writes to a V1 table, never changes the live wallet registry (`smart_wallets`) and is never read by the
scanner's score, the paper bots or the live copy trader (enforced by `tests/test_sm_engine.py`).

## 1. Audit of Smart Money V1 (what exists today)

| Topic | V1 behaviour | Consequence |
|---|---|---|
| Discovery | `smart_money.auto_discover`: top holders, at signal time, of tokens that later gained >= `smart_auto_win_gain_pct`; `wallet_scout`: early buyers of tokens that made the live bots money or paper +200 %; Birdeye: top traders of winners | Every source is **outcome-conditioned**. Wallets are chosen because the tokens they held went up afterwards (look-ahead and survivorship bias). Their past "hit rate" cannot be evaluated on the same tokens. |
| Selection | A wallet enters once it shows up for enough winners; manual adds; disable by hand or by `wallet_check` | No sample-size, recency or decay rule; no history of when a wallet became trusted. |
| Attribution | `scoring_engine.score_smart_money`: 15 points if any tracked wallet is among the token's holders, else a heuristic on average trade size | Holding counts the same as buying early or buying late; ten wallets from one owner count as ten. |
| PnL / activity | `wallet_tracker` writes `wallet_trades` with float amounts priced by DexScreener **at detection**, cost basis from the average buy price | Float rounding; price at detection, not at execution; transfers and airdrops look like zero-cost buys; no fees. |
| Copy latency | `live.py` copies `WalletTrade` rows younger than `MAX_TRADE_AGE_SECONDS` | Detection delay (polling) + processing + execution is never measured; no evidence the edge survives it. |
| Duplicates | Unique on `tx_hash`; the same owner behind many wallets is not detected | Inflated "many smart wallets bought" signals. |
| Provider limits | Helius on the trading key, Birdeye on a paid key, DexScreener public | Research calls would compete with the trading path. V2 uses only the public `SOLANA_RPC_URL` with its own budget. |

Sirb's own trading wallets (`trading_accounts.pubkey`) appear in `wallet_trades` because the tracker follows them.
V2 excludes them everywhere (import, discovery, API answers).

## 2. Architecture

```
wallet_trades (V1, read-only) ─┐                         ┌─> intel_sm_wallet_metrics  (score, dims, copyability)
public Solana RPC (budgeted) ──┼─> intel_sm_wallet_txs ──┼─> intel_sm_registry_events (append-only lifecycle)
captured snapshots (Phase 1) ──┘   (exact movements)     ├─> intel_sm_edges -> intel_sm_clusters (versioned)
                                                         ├─> intel_sm_token_scores (V1 points vs SM V2, shadow)
                                                         └─> intel_sm_wallet_entries -> intel_signal_events
                                                              (strategy sm_wallet_entry) -> outcome tracker
```

Package `app/intel/sm/`: `reconstruct` (movements and ledger), `metrics`, `scoring`, `classify`, `registry`,
`copyability`, `graph`, `cluster`, `insider`, `accumulation`, `discovery`, `sync`, `attribution`, `validate`,
`providers`, `engine`. The engine runs inside the scanner worker as one background task, each step inside
`intel_slot` (at most `INTEL_MAX_DB_SESSIONS` research sessions), under a lease so only one worker runs a pass.

## 3. Point-in-time rules

* Every registry event has `effective_at >= evidence_until`; `event_row` refuses backdating.
* `registry_at(t)` replays events with `effective_at <= t`; history is append-only.
* Movements carry `block_time` and `detected_at` (fetch time). Metrics as of `t` only use movements with
  `detected_at <= t`; graph edges only count when `available_at <= t`; clusters are recomputed as of `t`.
* Outcome-conditioned wallets (from V1 sources) get `first_eligible_at = first_observed_at` and only trades after
  that count toward their score.
* Wallet entries are attributed with the wallet's registry state **at detection time**, not today's.

## 4. Provider limits and budgets

| Provider | Use | Limit in V2 |
|---|---|---|
| Public Solana RPC | wallet history sync (`getSignaturesForAddress`, `getTransaction`) | `INTEL_SM_RPC_PER_MINUTE` (60) with `INTEL_SM_RPC_RESERVE` (30) kept for the scanner; per-run cap `INTEL_SM_SYNC_MAX_CALLS`; circuit breaker; checkpoint per wallet |
| Jupiter price | SOL/USD series for USD valuation | one call per pass |
| DexScreener / Gecko | price paths (Phase 1 outcome tracker) | unchanged |
| Helius, Birdeye | **not used** by V2 (trading key and paid key) | — |

## 5. Storage

Ten additive tables (`intel_sm_*`). Movements and metrics follow `INTEL_SM_RETENTION_DAYS` (180); registry events,
discoveries and entries are kept. See `TEST_REPORT.md` for the synthetic storage measurements.

## 6. Turning it on (staging first)

1. `INTEL_SM_ENABLED=true` (imports `wallet_trades`, scores, clusters, attribution). No RPC calls.
2. Check `/research` → Smart Money and `/api/research/health`; scanner cycle time unchanged.
3. Only then `INTEL_SM_SYNC_ENABLED=true` for on-chain history, with the default budgets.

Related: `WALLET_SCORING.md`, `WALLET_CLASSIFICATION.md`, `WALLET_CLUSTERING.md`, `COPY_LATENCY_RESEARCH.md`,
`SMART_MONEY_VALIDATION.md`.
