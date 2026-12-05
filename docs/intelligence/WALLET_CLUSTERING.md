# Wallet graph and clustering (`cl-1.0.0`)

## Edges (`graph.py`)

Each edge has src, dst, kind, confidence, event time, `available_at` (when Sirb could have known it), source and
references (tx keys). Kinds:

* `funding` — a SOL transfer that is the first funding of the destination wallet.
* `direct_transfer` — tokens or SOL sent between two tracked wallets.
* `coordinated_entry` / `synchronized_exit` — both wallets bought (sold) the same token within 60 s, on at least
  3 different tokens (pairwise work bounded to the earliest 50 buyers per token, 50,000 edges per build).
* `dev_funding` — the token creator funded an early buyer.

Program, router, system and exchange addresses (`SOLANA_NON_TRADERS`, known programs, `INTEL_SM_INFRA_ADDRESSES`)
and any address that funded more than 50 wallets are infrastructure: they never create a link.

## Pair evidence and links (`cluster.py`)

Per kind the strongest edge counts; repeated funding / transfers add up to +0.15. Kinds combine as independent
evidence: p = 1 − Π(1 − c). Two wallets are **linked** only when p >= 0.8 **and** the evidence comes from at least
two kinds, or from repeated (>= 2) direct funding / transfers. A single shared funder (c = 0.45) is never enough.
Pairs with 0.5 <= p < 0.8 are kept as **uncertain**. Linked pairs are joined with union-find.

## Versions, merges, splits

Clusters are recomputed as of each pass with the edges available then and stored with `algo_version`;
`diff(prev, cur)` records new / same / grew_or_shrank / merge / split per cluster.

## Independent wallet count

For a token, `independent_count(buyers)` = number of distinct groups (cluster or lone wallet) minus half of each
uncertain link between two groups. Three buyers from one cluster count as one.

## Limits

Funding history only goes as far back as the synced history (`INTEL_SM_HISTORY_DAYS`). Without sync enabled,
only V1 trades exist, so only coordination edges can appear. A cluster is a statistical grouping, not an identity.
