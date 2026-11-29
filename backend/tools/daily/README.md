# Daily bot analysis (user's request 2026-11-29)

Read-only scripts for the daily review of the paper and live bots.

- `feat_export.py`: run on the server (`docker compose exec -T api python - < feat_export.py > feats.jsonl`): every
  closed paper trade of the last 7 days with the features known at entry (curve snapshot `c_*`, the copied
  wallet's trade `w_*`, the scanner signal `s_*`).
- `filter_search.py feats.jsonl`: run locally. Single-feature filters per strategy that beat the unfiltered strategy
  in both halves of the week (time split), with the average without the 3 best trades as an outlier check.
- `live_results.py`: run on the server. Real and dry accounts' closed trades of 7 days by account and wallet, and
  real copies by price paid vs the leader.

A filter is only worth a paper variant when it holds in both halves, keeps a fair share of the trades and stays
positive without the top 3 trades. Many cuts are tried, so expect some false positives: confirm on paper first.
