# Decision gates (Phase 8): dg-1.0.0, research labels only

`app/intel/alpha/gates.py` turns the separate dimensions into one research decision. Every gate is evaluated and
recorded, even after one fails. The decision is the outcome of the **first** failing gate, and every failure is
kept as a reason code. No gate can trigger a trade. The output is a label in `intel_av2_evaluations`.

## Order

| # | Gate | Fails when | Decision |
|---|---|---|---|
| 1 | security | a confirmed hard security failure (`SEC_*`) | REJECTED_SECURITY |
| 2 | data | critical data missing (price, liquidity, security), or an input stamped after `as_of` (`DATA_INVALID_*`) | INSUFFICIENT_DATA |
| 3 | manipulation | risk score above 60 (`RISK_SCORE_*`), or an observed high-severity indicator (`MANIP_*`: deployer-funded buyers, bundled launch, sniper concentration, developer accumulation, liquidity deterioration, rapid liquidity removal) | REJECTED_MANIPULATION |
| 3b | liquidity | reported liquidity below the minimum ($5k; $25k on Ethereum; not applied to a bonding curve, whose reserves are priced by the execution gate), or a drop of 40 % or more in 15 min | REJECTED_LIQUIDITY |
| 4 | execution | execution INFEASIBLE | REJECTED_EXECUTION |
| 5 | entry timing | entry class TOO_LATE or REJECT / WAIT_FOR_PULLBACK or WAIT_FOR_CONFIRMATION (other classes pass here and are caught by gate 8) | REJECTED_LATE_ENTRY / WAIT_FOR_CONFIRMATION |
| 6 | opportunity | score unknown / below 40 (`OPP_<score>_BELOW_40`) / 40–60 | INSUFFICIENT_DATA / REJECTED_LOW_OPPORTUNITY / WATCH |
| 7 | confidence | data confidence below 0.5 (below 0.25 → INSUFFICIENT_DATA) | WATCH / INSUFFICIENT_DATA |
| 8 | classification | security unknown (`SEC_UNKNOWN_NOT_SAFE`), or the entry class is not ENTER_CANDIDATE | WATCH |

All pass → **SHADOW_ENTRY_CANDIDATE**, a research label: nothing is bought.

REJECTED_LOW_OPPORTUNITY is an addition to the suggested decision list. Weak opportunities are kept for research
but are not "watch" material.

## Invariants (tested)

* Unknown security can never reach SHADOW_ENTRY_CANDIDATE: at most WATCH.
* A high opportunity score cannot override gate 1.
* The same evidence always gives the same decision and reason codes.

## Ablations

`ablations` re-runs the gates on the identical candidate at the identical moment with one component switched off:
no manipulation, no entry timing, no execution, no liquidity, no confidence, opportunity and risk only. The
results are stored with the evaluation. That is how [SCORING_VALIDATION.md](SCORING_VALIDATION.md) compares variants
without evaluating anything a second time.
