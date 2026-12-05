"""Isolated dry rehearsal of the Jupiter path: one unsigned buy (and optionally a sell) through the real pre-sign checks.

    python -m app.dry_rehearsal --wallet <PUBLIC ADDRESS> --mint <TOKEN MINT> [--usd 5] [--sell-raw N] [--json]

Why: production runs with every buy paused, so the dry engine never trades and `JupiterExecutor.rehearse` (the
live path up to signing: H1 minimum present, independent quote check, Jupiter's /swap build, minimum bound to the
evaluated quote, tx_guard) is never exercised. This runs that same code once, on demand, outside the engine.

What it never does (see docs/security/ISOLATED_DRY_REHEARSAL.md):
  - load or read a private key: the executor is built with `live=False` and no key; only a PUBLIC address is given;
  - sign, simulate or send: `rehearse` stops before signing, and a dry executor refuses every sending RPC
    (`_may_send`); a signing attempt would fail on the missing key;
  - touch the database, Redis, the pause flags or the accounts: nothing here opens a session;
  - move funds: the wallet may be empty; Jupiter only needs its address to build the transaction.

Exit code: 0 every rehearsed side passed the checks; 1 a check refused or a provider failed (the reason is printed);
2 bad arguments.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from app.live import LAMPORTS, SOL_MINT, JupiterExecutor, SwapError


def _is_address(s: str) -> bool:
    try:
        from solders.pubkey import Pubkey

        Pubkey.from_string(s)
        return True
    except Exception:  # noqa: BLE001
        return False


async def rehearse(x: JupiterExecutor, mint: str, usd: float, sell_raw: int | None,
                   slippage_bps: int | None) -> list[dict[str, Any]]:
    """Rehearse a buy of `usd` and, when `sell_raw` is given, a sell of that many raw tokens. One result per side;
    a refusal is a result (ok=False), not an exception."""
    if x.mode != "dry" or x.kp is not None:
        raise SystemExit("refusing: the rehearsal executor must be dry and hold no key")
    out: list[dict[str, Any]] = []
    sol_usd = await x.sol_price()
    lamports = int(usd / sol_usd * LAMPORTS)
    sides = [("buy", SOL_MINT, mint, lamports)] + ([("sell", mint, SOL_MINT, sell_raw)] if sell_raw else [])
    for side, a, b, amount in sides:
        res: dict[str, Any] = {"side": side, "mint": mint, "amount": amount, "ok": False}
        try:
            q = await x.quote(a, b, amount, slippage_bps)
            res["out_amount"] = int(q["outAmount"])
            res["route_hops"] = len(q.get("routePlan") or [])
            if side == "buy":
                exp = x._expect("buy", mint, int(amount * 1.02) + 1, "jupiter")
            else:
                exp = x._expect("sell", mint, amount, "jupiter", in_amount=amount)
            checked = await x.rehearse(q, exp)
            res.update(checked, ok=True)
        except (SwapError, Exception) as exc:  # noqa: BLE001  (QuoteRefused, TxRejected, HTTP errors: all refusals)
            res["refused"] = f"{type(exc).__name__}: {exc}"[:300]
        out.append(res)
    return out


async def _run(wallet: str, mint: str, usd: float, sell_raw: int | None, slippage_bps: int | None):
    from app.config import get_settings

    s = get_settings()
    x = JupiterExecutor(s, live=False)            # no key, no Sender URL: cannot sign or send
    x.pubkey = wallet                              # public address only: Jupiter builds for it
    try:
        return await rehearse(x, mint, usd, sell_raw, slippage_bps), str(s.live_quote_check or "off")
    finally:
        await x.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--wallet", required=True, help="PUBLIC address the transaction is built for (never a key)")
    ap.add_argument("--mint", required=True, help="token to rehearse")
    ap.add_argument("--usd", type=float, default=5.0, help="buy size in USD (default 5); nothing is spent")
    ap.add_argument("--sell-raw", type=int, default=None, help="also rehearse a sell of this many raw tokens")
    ap.add_argument("--slippage-bps", type=int, default=None)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if not _is_address(a.wallet) or not _is_address(a.mint):
        print("--wallet and --mint must be base58 public addresses (a private key is never accepted)", file=sys.stderr)
        return 2
    if a.usd <= 0 or a.usd > 100 or (a.sell_raw is not None and a.sell_raw <= 0):
        print("--usd must be in (0, 100] and --sell-raw positive", file=sys.stderr)
        return 2
    results, qmode = asyncio.run(_run(a.wallet, a.mint, a.usd, a.sell_raw, a.slippage_bps))
    if a.json:
        print(json.dumps({"quote_check": qmode, "results": results}, indent=1))
    else:
        print(f"quote check mode: {qmode} (the independent checker is not started by this tool; see the doc)")
        for r in results:
            verdict = "PASS" if r["ok"] else "REFUSED"
            extra = (f"min_out={r.get('min_out')} instructions={r.get('instructions')} signatures=0 sent=False"
                     if r["ok"] else r.get("refused", ""))
            print(f"{r['side']:<4} {verdict:<7} out={r.get('out_amount')} hops={r.get('route_hops')} {extra}")
    return 0 if results and all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
