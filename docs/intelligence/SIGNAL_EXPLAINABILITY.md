# Signal explainability (Phase 8): xp-1.0.0

Every Alpha V2 evaluation carries a structured explanation (`app/intel/alpha/explain.py`), built only from stored
evidence.

## Contents

* **Why the token was discovered:** the discovery sources and the first time each one saw it.
* **Opportunity:** the strongest and weakest components.
* **Smart money:** which smart wallets contributed (never Sirb's own trading wallets), how many independent
  entities, and their net flow.
* **Entry:** the market phase with its evidence and confidence, freshness, extension and the entry class.
* **Execution feasibility:** the basis (curve reserves or reported liquidity), the costs and the break-even move.
* **Risk:** risk indicators, each marked observed or inferred.
* **Gaps and decision:** the missing data, and every gate's result with its reason codes.

## Reason codes

Reason codes are deterministic strings, for example `SEC_<FAILURE>`, `DATA_INVALID_<FIELD>`, `ENTRY_TOO_LATE`,
`OPP_35_BELOW_40` and `SEC_UNKNOWN_NOT_SAFE`. The same evidence always gives the same codes, so evaluations can be
grouped and counted by reason.

## Summary

`summary` is a fixed template over these fields. An LLM could later turn the structure into prose, but it would
receive only this structure, could not add facts, and would have no way to change a gate or authorise a trade.
None is used now.

On the dashboard, **Research → Alpha V2 → evaluation detail** shows the scores, gates, ablations and explanation,
and a "Reproduce" button that recomputes the evaluation from the stored inputs.
