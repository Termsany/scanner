# Deployer reputation (Phase 6, §15): point in time, `dr-1.0.0`

Code: `app/intel/early/deployer.py`. Tables: `intel_ed_launches` (one row per launch) and
`intel_ed_deployer_snapshots`.

## Launches and outcomes

A launch is recorded from `TOKEN_CREATED`: deployer, creation time and its time source, and the developer's initial
share. The engine adds facts to it when Sirb learns them:

* graduation;
* the developer's first sell (`dev_sold_at`, from streamed swaps by the deployer);
* a liquidity removal that is not a migration;
* max curve progress.

The **outcome** is labelled when Sirb can state it, and **stamped with that time** (`outcome_known_at`):

* `graduated`: from the graduation event (known at detection);
* `rugged`, after 24 h: a non-migration liquidity removal, or the developer selling within 1 h of launch;
* `died`, after 24 h: neither of the above, and no graduation;
* `open`: until then.

## Leakage rule

For a token launched at t, the deployer's history includes only:

* launches **created before t**,
* whose outcome was **known before t** (`outcome_known_at ≤ t`),
* excluding the token itself.

A rug that became known an hour after t does not count against the deployer at t
(`test_deployer_history_never_uses_outcomes_learned_later`).

## Scores: reputation, risk and confidence are separate

* **Reputation** (0–100):
  - the graduation rate shrunk toward a prior of 5 % with K = 5 pseudo-launches;
  - recency weighting: weight 0.5^(age / 30 days);
  - 100 means a shrunk graduation rate of 20 % or more.
* **Risk** (0–100): from shrunk rates of rugged launches (0.5), fast developer sells (0.3) and security flags
  (0.2). It adds 15 for launch spam (3 or more launches in 24 h). Security flags are not populated yet: V1 keeps
  only the latest audit per token, which is not point in time, so that term stays at its prior.
* **Confidence**: `n_known / (n_known + K)`.

**No history is not bad history.** A new deployer gets:

* reputation `None`;
* confidence 0;
* risk equal to the prior (30), with the reason `no_history`.

It is not penalised beyond the base rate (`test_new_deployer_is_not_penalised_for_no_history`). In the
manipulation risk score, the deployer dimension is weighted by its confidence.

## Evidence kept

Each snapshot keeps:

* launches before t and known outcomes;
* outcome counts;
* shrunk rates;
* launches in the last 24 h;
* funders seen;
* coverage (known / all);
* reasons: `rug_history`, `fast_dev_selling`, `launch_spam`, `graduation_history`, `no_history`.

## Limitations

* Only launches Sirb saw through the tap. A deployer's earlier launches before research was switched on are
  unknown: the history starts empty, not clean.
* Funding-source relationships come from Smart Money V2 edges. Without a sync they are empty and reported that way.
* "Rugged" includes a fast developer sell. That is common on pump.fun and is not proof of intent. It is a
  risk-history label, not an accusation.
