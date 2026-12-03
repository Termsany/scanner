# Dry runs rehearse the Jupiter path

**Status:** prepared on `security/jupiter-dry-coverage`. It has not been deployed. `LIVE_QUOTE_CHECK` stays
`shadow` by default; enforcement is not switched on.

## The gap (M1)

`LIVE_MODE=dry` stopped right after Jupiter's quote: the dry fill was priced from the quote, and everything the
live path does next was skipped:
- the H1 minimum-output rule;
- the independent quote check;
- Jupiter's `/swap` build;
- binding the built route's minimum to the evaluated quote;
- tx_guard.

A dry canary therefore said nothing about whether those checks would let live trades through, or refuse them.

## What changes

`JupiterExecutor._send` is split in two:

| Part | Does | Used by |
|---|---|---|
| `_build_checked(q, expect)` | H1 minimum present → quote check (entry / exit rules) → Jupiter `/swap` build → parse → H1 binding (`expect.min_out = otherAmountThreshold`) → tx_guard | live sends **and** dry rehearsals |
| the rest of `_send` | sign → optional simulation → `_send_tx` | live only |

**`rehearse(q, expect)`** runs `_build_checked` and stops. A dry account that has a wallet address rehearses every
Jupiter buy and sell. Refusals and errors fail the dry trade exactly as they would fail the live one.
- Switch: `LIVE_DRY_REHEARSE_JUPITER` (default `true`).
- A dry account without an address keeps the old quote-only dry run, because Jupiter cannot build a swap without
  the payer.

**Not part of the rehearsal: simulating the transaction.** A dry wallet is usually unfunded, so a simulation would
fail for reasons a live wallet would not have. The live path still simulates (`LIVE_TX_SIMULATE_JUPITER`).

## No real transaction from a dry executor

**One rule decides this.** `JupiterExecutor._may_send()` raises unless the executor is live, and logs a critical
line, because getting there in dry mode is a bug. It is called:
- in `_rpc` for every sending method (`sendTransaction`, `sendBundle`, `sendRawTransaction`), whoever calls it,
  withdrawals included;
- in `_send_sender` (Helius Sender);
- in `_send`, before the Jupiter swap is signed;
- in `_send_tx`, before any provider transaction is signed and sent.

**The dry executor is built with `live=False`.** It therefore has no Sender URL and no reason to sign. The tests
replace its keypair with an object that fails on any use.

## Tests (`backend/tests/test_jupiter_dry_rehearsal.py`, 23)

- **Dry buy and sell:**
  - Jupiter builds the swap once;
  - tx_guard sees `min_out == otherAmountThreshold`;
  - no signing;
  - no send, Sender call or simulation.
- **H1:**
  - a quote with no minimum is refused before the build;
  - a built route whose minimum is lower than the quote's is refused (buy and sell).
- **Quote validation under `enforce`, on throwaway test executors.** The real `QuoteChecker` runs with fake
  providers.

  | References | Entry | Exit |
  |---|---|---|
  | agreeing | passes | passes |
  | stale | refused | passes, sent unverified by policy |
  | providers down | refused | passes, sent unverified by policy |
  | manipulated (they disagree) | refused | passes, sent unverified by policy |
  | quote far below the market | refused | refused |

  Also tested:
  - enforce with no checker running: entries refused, exits pass;
  - the shipped default is `shadow`, and shadow never blocks.
- **Providers:** a failed Jupiter build, or garbage in place of a transaction, fails the dry trade.
- **Sending:** `sendTransaction`, `sendBundle`, Sender, `_send` and `broadcast_transfer` are all refused by a dry
  executor, and not one request reaches the mocked network.
- **Unchanged behaviour:**
  - without a wallet address, the dry run stays quote-only;
  - the switch turns the rehearsal off.

## Operational effect and risks

- **One more Jupiter call per dry trade** (`/swap`, on the low-priority queue behind real-money calls).
- **Dry trades can now fail where they used to "fill".** That is the point: the canary shows what live would
  refuse. Watch the logs for `quote check`, `refused before signing` and `swap build failed` during the dry stage.
- **Rollback:** set `LIVE_DRY_REHEARSE_JUPITER=false` (no deploy needed), or deploy the previous commit.
