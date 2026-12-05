# Entry Timing Intelligence (Phase 8): EXPERIMENTAL, SIMULATED

Opportunity and entry are different questions. A strong token can already be too expensive, too illiquid, too
volatile or too late. `app/intel/alpha/timing.py` (et-1.0.0-exp) answers only the entry question, with pure
functions of point-in-time features. Its output is a research label, never a trading instruction.

## Price extension (0 = not extended, 100 = very extended)

The extension is measured in volatility units, with no fixed percentage. A +60 % move is ordinary for a
10-minute-old curve token and extreme for a pool that is a day old.

* **Reference.** The return since discovery or since the first qualified smart entry. If neither exists, the 1-hour
  return is used and the basis is recorded.
* **Expected move.** `max(age floor, realised 15-min volatility) × sqrt(elapsed / 15 min)`, with elapsed time capped
  at 6 h. The age floors are < 15 min: 25 %, 15 min–1 h: 15 %, 1–6 h: 8 %, 6–24 h: 5 %, > 24 h: 3 %.
* **Price part.** `z / z_full × 100`, with `z_full = 4`.
* **Non-price signs of a late entry.** Price rising much faster than liquidity grew (a thin book moved it), the buy
  side fading (volume acceleration below 1, no buyer growth), and qualified wallets selling.

## Freshness and decay

FRESH / WEAKENING / STALE / INVALIDATED for the evidence and for an episode that already exists.

* **Exponential decay** with `half_life_s` = 600. The thresholds are fresh 300 s, weakening 900 s and stale 1800 s
  (180 / 480 / 900 s for tokens under 15 minutes old).
* **No dated evidence** gives STALE.
* **A timestamp after `as_of`** is invalid input and never makes a signal look fresher.
* **After an episode ended** (EXPIRED or INVALIDATED), evidence older than its end gives STALE: "no fresh evidence
  since the previous signal ended". A token cannot re-signal on the same evidence.
* **An active episode past `expires_at`** gives STALE with `expired = true`.
* **INVALIDATED** when one of these holds since the episode started:
  - liquidity fell by 40 % or more;
  - risk rose by 20 points or more;
  - the phase turned to distribution or liquidity deterioration;
  - execution went from feasible to infeasible;
  - the price rose more than 30 % since the episode began (a rise of more than 15 % already gives WEAKENING).

## Detectors (research only)

Detectors: accumulation breakout, liquidity-supported breakout, failed breakout, healthy pullback,
re-accumulation, distribution after breakout, momentum exhaustion.

Each needs evidence beyond price. With chart prices only, a detector reports `detected: false` with the reason
"price-only evidence", and missing tick data lowers its confidence.

## Entry Timing Score

Weighted components: freshness 0.15, phase 0.20, persistence 0.10, extension 0.20 (inverted), liquidity support
0.10, execution 0.15, distribution 0.10 (inverted). Missing components drop out and the weights are renormalised.
Coverage is the known share of the weight. A zero total weight gives no score.

## Classification (fixed order)

1. Score missing, or coverage below 0.5 → **INSUFFICIENT_DATA**.
2. Phase INACTIVE → **REJECT**.
3. Distribution or liquidity deterioration, evidence INVALIDATED, or execution INFEASIBLE → **REJECT**.
4. Extension ≥ 80, or phase EXHAUSTION → **TOO_LATE**. Lateness needs no phase: an entry that has run far is late
   whatever the phase.
5. Phase OVEREXTENDED, or extension ≥ 60 → **WAIT_FOR_PULLBACK**.
6. Phase UNKNOWN → **INSUFFICIENT_DATA**.
7. Evidence STALE → **WATCH**.
8. Score ≥ 60 in an accumulation, pre-breakout, breakout, pullback or re-accumulation phase →
   **ENTER_CANDIDATE**. Early accumulation also needs a score of at least 70; below that it is
   **WAIT_FOR_CONFIRMATION**.
9. Score ≥ 40 → **WATCH**, or **WAIT_FOR_CONFIRMATION** in early accumulation.
10. Otherwise → **REJECT**.

The decision gates map these classes to decisions ([DECISION_GATES.md](DECISION_GATES.md)): TOO_LATE and REJECT
become REJECTED_LATE_ENTRY, and the two WAIT classes become WAIT_FOR_CONFIRMATION.

## Validation status

The order and thresholds are priors. Whether ENTER_CANDIDATE beats WATCH or V1 on outcomes after costs is
measured by the shadow comparison ([SCORING_VALIDATION.md](SCORING_VALIDATION.md)). No result exists yet.

Tests: `tests/test_alpha_v2.py`. They cover too-late entries, stale signals, re-signal after expiry, future
timestamps and NaN / Infinity inputs.
