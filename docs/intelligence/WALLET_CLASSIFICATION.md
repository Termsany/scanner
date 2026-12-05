# Wallet classification (`wc-1.0.0`)

Labels are **hypotheses with a confidence level (low, medium, high) and the evidence behind them**. A wallet can
have several. They are recomputed point-in-time with the metrics.

| Label | Evidence | Effect |
|---|---|---|
| infrastructure | listed program / router / authority, or funds > 50 wallets | excluded from scoring and graph |
| exchange | listed exchange address | excluded |
| mev_sandwich / arbitrage_bot | many same-second round trips | excluded at medium/high |
| market_maker | very high trades per day with balanced sides | excluded at medium/high |
| scalper | median hold < 5 min | kept; copyability usually low |
| momentum_trader / swing_trader / long_term_holder | median hold bands | kept |
| early_accumulator | many entries within 60 min of pool creation | kept |
| airdrop_farmer | many unpaid receipts | kept, unknown-cost lots |
| developer_associated | funded by / funds token creators | insider indicator |
| coordinated | member of a cluster (confidence from the cluster) | independence dimension |
| unknown | nothing matched | — |

A label never states who owns a wallet. `developer_associated` and `coordinated` are risk indicators, not
accusations.
