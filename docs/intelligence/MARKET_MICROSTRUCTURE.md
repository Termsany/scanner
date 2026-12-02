# Market microstructure of early pump.fun tokens (what Sirb can and cannot observe)

## The bonding curve

A pump.fun token trades on a bonding curve until it graduates. The curve account holds:

* virtual token and SOL reserves, which set the price;
* real reserves (the SOL actually paid in, and the tokens left to sell);
* the supply;
* a `complete` flag.

Price = virtual SOL / virtual tokens (lamports per 10^6 base units). Progress = 1 − real tokens left / 793.1 M.

At graduation the liquidity migrates to a PumpSwap pool. **That migration is a liquidity "removal" from the curve
and is not suspicious**; the anti-manipulation detectors treat it that way.

Consequences:

* **Net SOL flow is exact.** The change in the curve's real SOL reserve between two account updates is the net
  buy − sell volume in that interval, from integers, with no wallet attribution needed.
* **Curve price is a state, not a trade.** A curve-state tick is the marginal price after a slot. What a buyer paid
  depends on size: the swap tick's effective price is SOL paid / tokens received.
* **No order book.** Liquidity depth is the curve itself. A copier's price impact is deterministic given the
  reserves, so the copyability engine's impact model applies.

## Observable vs. not

| Quantity | Observable? | How |
|---|---|---|
| Price path at ~1 s | yes, for watched tokens | Helius account updates (processed commitment) |
| Each trade's wallet, side and size | yes, for streamed tokens | PumpPortal trades (provider floats) |
| Block time of each trade | **no** (receipt time only) | a sampled `getTransaction` for creations |
| Net flow | yes, exact | real SOL reserve deltas |
| Holder count / distribution | **no** | not in open feeds; supply shares are estimated from observed swaps |
| Token transfers between wallets | **no** | concentration excludes transfers (stated as approximate) |
| LP holders after migration | **no** | |
| Funding relationships | partly | Smart Money V2 funding edges, for wallets it has synced |

## Who trades first

The first seconds mix several groups:

* the creator's initial buy, in the create transaction itself;
* sniper bots that buy in the same or the next slot;
* bundles of deployer-funded wallets;
* then discretionary and copy traders.

None of these is identifiable from timing alone. That is why bundle detection asks for funding links, and why
same-second activity is only ever "low".

## Discovery timing

The creation is visible on PumpPortal at receipt, typically within a second of the block. DexScreener lists the
pool later, after its own indexing and cache. The scanner sees it only once it passes discovery.

The latency module measures these gaps on identical tokens rather than assuming them (`EARLY_DISCOVERY.md`).
