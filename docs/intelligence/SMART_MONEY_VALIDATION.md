# Smart Money validation (`validate.py`)

## Data

Wallet entries (`intel_sm_wallet_entries`) become research signal events (strategy `sm_wallet_entry@1.0.0`) and
get outcomes from the same horizon engine as V1 signals (entry = detection time + latency, costs included).
Token scores (`intel_sm_token_scores`) carry V1's smart-money points and SM V2 for **the same candidates**.

## Rules

* Chronological only; walk-forward with 14-day train / 7-day test windows, purge and embargo equal to the label
  horizon (`stats.walk_forward`). Rules are fixed (not fitted), so folds measure stability.
* A group needs 30 measured entries over at least 10 tokens, otherwise it is marked insufficient and no
  difference is computed.
* Confidence intervals: bootstrap resampling whole tokens (token-cluster bootstrap), so many wallets buying one
  token cannot fake significance. Wilson interval for precision.
* Ablation: each score dimension alone and the full score are ranked against outcomes (AUC, Spearman).
* Cluster-aware: independent buyer count vs raw buyer count.
* The test split is used once per configuration (Phase 2 rule); nothing is tuned on it.

## Questions answered (each with n, CI and verdict)

V2-eligible wallets vs the V1 registry; high vs low score; early vs late entries; first vs repeat buys; raw vs
copy-adjusted returns; one wallet vs independent multi-wallet accumulation; cluster-adjusted vs raw counts;
recency-weighted vs unweighted; SM V2 vs V1's component; by chain, token age, liquidity and regime.

## Current results

None yet: the engine has not run on production data (it is off). Until each group has enough measured entries
the API and dashboard say "insufficient data", and no claim of better accuracy is made.
