# Isolated dry rehearsal of the Jupiter path

**Status:** prepared on `ops/isolated-dry-rehearsal`. It has not been deployed, and it has not been run against
production.

## Why

`JupiterExecutor.rehearse` (see [JUPITER_DRY_REHEARSAL.md](JUPITER_DRY_REHEARSAL.md)) runs everything the live
path does before signing:
- the H1 minimum is present;
- the independent quote check;
- Jupiter's `/swap` build;
- the minimum is bound to the evaluated quote;
- tx_guard.

It only runs when the dry engine trades. With every buy paused, it never trades, so a deployment cannot show that
these checks would let a real trade through, or refuse it. `app/dry_rehearsal.py` runs the same code once, on
demand, outside the engine.

## Guarantees (enforced in code, covered by `tests/test_dry_rehearsal_cli.py`)

| Never | How |
|---|---|
| reads a private key | The executor is built with `JupiterExecutor(s, live=False)` and no key. Only a **public** address is passed (`--wallet`). Anything that is not a 32-byte public address is refused (exit 2), a secret key included. `rehearse()` refuses an executor that is live or holds a key. |
| signs | `rehearse` stops after tx_guard. Signing would need the key, and there is none. |
| simulates or broadcasts | A dry executor refuses every sending RPC (`_may_send`) and has no Sender URL. The tests assert that no `sendTransaction`, `sendBundle`, `sendRawTransaction` or `simulateTransaction` is made. |
| enables buys / changes state | There is no database session and no Redis. The global and per-account pause flags, the accounts and `LIVE_MODE` are not read or written. |
| uses funds | The wallet may be empty. Jupiter only needs the address to build the transaction. The buy size is capped at $100 and defaults to $5. Nothing is spent either way. |

**Network calls:**
- Jupiter `/quote` and `/swap`;
- one SOL price lookup.

## Procedure

Prerequisites:
- the owner approves the run (it is read-only, but it runs inside production containers);
- buys stay paused;
- `LIVE_MODE` / `ETH_TRADER_MODE` / `LIVE_QUOTE_CHECK` are unchanged.

1. **Pick the inputs:**
   - a public wallet address, such as the dry account's address (from the dashboard; never a key);
   - one liquid token mint;
   - optionally, a raw token amount for a sell rehearsal.
2. **Run it in a one-off container.** It shares the worker's image and settings but is not the worker process.
   Nothing is restarted.

   ```
   docker compose run --rm --no-deps worker \
     python -m app.dry_rehearsal --wallet <PUBLIC_ADDRESS> --mint <MINT> --usd 5 [--sell-raw <N>] --json
   ```

   - `--no-deps` starts nothing else.
   - The process does not open the database, even though it is reachable.
3. **Read the result.** Each side gives one of:
   - `ok: true`, with `min_out`, `instructions`, `signatures: 0` and `sent: false`;
   - `ok: false`, with `refused: <reason>`, which is exactly what the live path would have refused.

   Exit codes:

   | Code | Meaning |
   |---|---|
   | 0 | every side passed |
   | 1 | a refusal |
   | 2 | bad arguments |
4. **Confirm that nothing changed:**
   - pause flags, open positions and price orders are the same as before;
   - the wallet balance is the same;
   - the worker's logs show no new trade.

   The sampling queries from the deployment monitor are enough.

## Limits

- **The independent quote checker is not started by this tool.**
  - With `LIVE_QUOTE_CHECK=shadow` (production), the quote check returns immediately here, as it does in the
    engine when no checker is running.
  - The quote-check rules themselves are covered by `tests/test_jupiter_dry_rehearsal.py`.
- **There is no transaction simulation.** An unfunded or partly funded wallet would fail it for reasons a live
  wallet would not have. Live sends still simulate.
- **A sell rehearsal is built for tokens the address may not hold.** Jupiter builds it anyway; tx_guard checks the
  route, not the balance.

## Rollback

The tool is a standalone module with no effect unless someone runs it. To remove it, revert the commit; nothing
else depends on it.
