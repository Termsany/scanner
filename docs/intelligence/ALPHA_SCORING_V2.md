# Alpha Scoring V2 (Phase 8): EXPERIMENTAL, SIMULATED

Alpha V2 is a **research** model. It runs only in the research worker and writes only research tables
(`intel_av2_*`, plus shadow rows in `intel_signal_events` with strategy `shadow:alpha_v2`). It is off by default
(`INTEL_ALPHA_V2_ENABLED=false`). No code path leads from it to paper or live trading. Every number below is an
**experimental prior**: chosen before any Alpha V2 outcome was measured, not fitted, not calibrated. A score is a
ranking on 0–100, **not a probability**.

## Separate dimensions, not one number

| Dimension | Module | Version | What it answers |
|---|---|---|---|
| Opportunity | `scores.opportunity` | op-1.0.0-exp | Is there real, early, organic demand? |
| Smart Money | `scores.smart_money` (from SM V2) | — | Did qualified wallets (never Sirb's own) take part? |
| Entry Timing | `timing` | et-1.0.0-exp | Is *now* a good moment, or is it late / stale? See [ENTRY_TIMING.md](ENTRY_TIMING.md). |
| Market phase | `phase` | mp-1.0.0-exp | Accumulation, breakout, distribution… See [MARKET_PHASES.md](MARKET_PHASES.md). |
| Liquidity & execution | `execution` | ex-1.0.0-exp | Can a research-sized position enter and exit at a sane cost? |
| Risk | `scores.risk` | rk-1.0.0-exp | Security, holder concentration, manipulation indicators. Unknown is not safe. |
| Data confidence | `scores.confidence` | dc-1.0.0 | How much of the evidence is present and fresh. |
| Regime | `regime` | rg2-1.0.0-exp | Market context, for segmentation only. See [MARKET_REGIMES.md](MARKET_REGIMES.md). |

The dimensions feed the [decision gates](DECISION_GATES.md). There is no single composite score that can
override a gate: a high opportunity score never passes a security failure.

## Feature dependencies (point in time)

`app.intel.alpha.load.load_contexts` reads, for one `as_of`:

* V1 capture snapshots (`intel_*` capture tables): V1 components, security, liquidity, price. Filtered on
  `available_at <= as_of`.
* Price observations and liquidity observations for the 2-hour lookback (`INTEL_ALPHA_V2_LOOKBACK_MINUTES`).
* Early-discovery ticks (`EdTick`), bucketed to one per 10 s. **Limit:** `EdTick` has no `available_at`; its
  ingestion time is taken to equal the tick timestamp. The tap forwards ticks within about 1 s, so this is a small
  look-ahead that has not been measured.
* Smart Money V2 token scores and early-discovery scores within 6 h (`SCORE_LOOKBACK`).
* The SOL/USD series (Smart Money sync), per tick via the nearest earlier point.
* The previous signal episode for the token, with its status rebuilt from the transitions recorded at or before
  `as_of`.

`features.build` then removes anything after `as_of`, NaN/Infinity, non-positive prices and duplicates, and records
the dropped counts and invalid inputs. An input stamped after `as_of` is a data-gate failure (`DATA_INVALID_*`),
not a silent drop.

## Experimental weights (av2-prior-1)

Opportunity (renormalised over the components that are known): early discovery 0.15, smart money 0.20,
accumulation 0.15, organic demand 0.15, liquidity growth 0.10, momentum quality 0.10, buyer growth 0.05, deployer
0.05, freshness 0.05.

Correlated evidence is not counted twice. Inside the groups `participation` (smart money, accumulation, buyer
growth) and `flow` (organic demand, momentum quality), the strongest member counts fully and the others add only
25 % of their distance: `min(top, 0.75·top + 0.25·mean(others))`.

Entry timing: freshness 0.15, phase 0.20, persistence 0.10, extension 0.20, liquidity support 0.10, execution 0.15,
distribution 0.10. Enter at ≥ 60, watch at ≥ 40.

Overrides apply in a fixed order: chain (Ethereum needs $25k liquidity), token age (< 15 min shortens freshness
windows), liquidity (< $20k allows a 12 % round trip). There are **no regime overrides** on purpose.

Configurations are validated (finite numbers, non-negative weights with a positive sum, ordered thresholds,
positive windows and sizes) and identified by a content hash. Research position sizes are part of the hash.

## Execution feasibility

Bases, best first: a read-only executable quote, the bonding-curve reserves, or DexScreener-reported liquidity
treated as a constant-product pool (lower confidence). Costs: swap fee, network and priority fee, token taxes
(unknown on EVM chains is reported as unknown, never as zero), price impact, and the slippage expected from the
entry delay. Output: FEASIBLE, MARGINAL, INFEASIBLE or UNKNOWN, with the break-even move.

**Limit: no quotes yet.** The only quote client lives in the live trader, and the research worker must not import
it. `INTEL_QUOTES_ENABLED` and `INTEL_QUOTES_PER_MINUTE` are reserved and do nothing; the worker warns if the flag is
set. A separate, read-only, rate-limited quote client for the worker needs a design review first (provider,
budget, secrets).

## Reproducibility

Every evaluation stores:

* the input snapshot (`inputs`) and its SHA-256 (`inputs_hash`);
* the configuration id and hash, and every module version;
* the overrides applied.

`GET /api/research/alpha/evaluations/{id}/reproduce` recomputes from the stored inputs and reports whether the
result is identical. An `eval_key` of (chain, token, as_of, config hash, every module version) makes a repeat pass a no-op.

## Signal lifecycle

Episodes: DETECTED → CONFIRMED → CANDIDATE ⇄ WAITING → EXPIRED or INVALIDATED (terminal, never reopened). Every
change is an append-only transition with time and reasons. A new episode needs evidence newer than the end of the
previous one. Details: `app/intel/alpha/lifecycle.py`.

## Shadow outcomes and sampling

Each SHADOW_ENTRY_CANDIDATE becomes a shadow `intel_signal_events` row, measured by the existing outcome engine at
the same horizons as V1. Non-candidates are sampled deterministically by hash of (chain, token, hour) at
`INTEL_ALPHA_V2_SAMPLE_RATE` (0.25), with `sample_weight = 1/rate`. That lets V1, V2 and the ablations be compared on
one population ([SCORING_VALIDATION.md](SCORING_VALIDATION.md)).

## Cost and storage

* **CPU:** one pass every 300 s, at most 100 tokens; unchanged tokens are skipped. Pure Python, no paid provider, no
  new infrastructure.
* **Storage, measured:** an evaluation row is about 26–27 KB of JSON (SQLite, synthetic token with a 2-hour path at
  one point a minute); the input snapshot is about half. Real tokens with tick data can be larger. That figure was
  measured with ticks bucketed to 10 s and not yet on production data.
* **Upper bound:** 100 tokens × 12 passes/h × 24 h × 27 KB ≈ 0.78 GB a day if every token changed every pass. Rows
  not linked to an episode or an outcome event are deleted after `INTEL_ALPHA_V2_RETENTION_DAYS` (30). Staging must
  measure the real rate before this runs for weeks ([STAGING_CHECKLIST.md](STAGING_CHECKLIST.md)).

## API and dashboard

`/api/research/alpha/*` (admin, MFA required): overview, evaluations and their detail, reproduce, token history,
signals, compare and calibration. Every response carries
`{experimental: true, simulated: true, calibrated: false, live_execution: false}`. The dashboard tab
**Research → Alpha V2** shows the same labels on every panel.

## Settings

`INTEL_ALPHA_V2_ENABLED` (false), `INTEL_ALPHA_V2_INTERVAL_SECONDS` (300), `INTEL_ALPHA_V2_TOKENS_PER_PASS` (100),
`INTEL_ALPHA_V2_LOOKBACK_MINUTES` (120), `INTEL_ALPHA_V2_POSITION_SOL` (0.5), `INTEL_ALPHA_V2_POSITION_USD` (100),
`INTEL_ALPHA_V2_CONFIG` (av2-prior-1), `INTEL_ALPHA_V2_SAMPLE_RATE` (0.25), `INTEL_ALPHA_V2_RETENTION_DAYS` (30).
