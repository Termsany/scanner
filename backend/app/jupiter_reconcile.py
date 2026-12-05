"""Read-only reconciliation of live positions against the wallet's on-chain history, for Jupiter limit orders.

    python -m app.jupiter_reconcile --position 1039 --position 1067 [--json]

For each position: read the wallet's transactions of that token (from `lookback` hours before it opened to when it
closed, or now), sort them into a ledger (swaps by the owner, Jupiter order fills, deposits into an order vault,
cancels, plain transfers) and compare with what the database booked. Prints the differences and the corrections
it would propose: what to add (a fill that was missed) or replace (a deposit booked as a $0 sale).

It never writes: the database session is read-only (PostgreSQL `SET TRANSACTION READ ONLY`), no key is loaded and
nothing is signed. Applying a correction is a separate, approved change.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy import select, text

from app.live import JupiterExecutor, utc


@dataclass
class Entry:
    sig: str
    at: str
    kind: str                  # swap_buy | fill_buy | swap_sell | fill_sell | deposit | cancel | transfer_in | transfer_out
    tokens_raw: int            # + into the wallet / out of it as a sale; deposits and cancels are signed too
    sol: float = 0.0           # paid (buys) or received (sells)
    usd: float = 0.0           # stablecoins paid / received
    peer: str | None = None    # vault or other wallet


@dataclass
class Report:
    position_id: int
    symbol: str
    mint: str
    status: str
    ledger: list[Entry] = field(default_factory=list)
    booked: dict[str, Any] = field(default_factory=dict)
    chain: dict[str, Any] = field(default_factory=dict)
    differences: list[str] = field(default_factory=list)
    proposed: list[dict[str, Any]] = field(default_factory=list)


def ledger(history: list[tuple[str, dict[str, Any]]], mint: str, vaults: set[str]) -> list[Entry]:
    """Sort one token's transactions. `vaults`: known order vaults; more are learned from the fills seen here."""
    deposited = {(to, m) for _, d in history for m, (to, _) in (d.get("moved_out") or {}).items()}
    vaults = set(vaults) | {d["vault"] for _, d in history if d.get("vault")}
    vaults |= {v for _, d in history for m, (v, _) in (d.get("order_sales") or {}).items() if (v, m) in deposited}
    out: list[Entry] = []
    for sig, d in history:
        at = d["at"].isoformat() if hasattr(d["at"], "isoformat") else str(d["at"])
        raw = d["tokens"].get(mint, 0)
        if mint in (d.get("order_sales") or {}):
            v, n = d["order_sales"][mint]
            # only from a wallet the owner deposited this mint into; otherwise shown, never counted as ours
            kind = "fill_sell" if (v, mint) in deposited else "unverified_fill"
            out.append(Entry(sig, at, kind, n, max(d["sol"], 0.0), max(d["usd"], 0.0), v))
        elif mint in (d.get("moved_out") or {}):
            v, n = d["moved_out"][mint]
            out.append(Entry(sig, at, "deposit" if v in vaults else "transfer_out", -n, peer=v))
        elif mint in (d.get("moved_in") or {}):
            v, n = d["moved_in"][mint]
            out.append(Entry(sig, at, "cancel" if v in vaults else "transfer_in", n, peer=v))
        elif raw > 0 and d.get("vault"):
            out.append(Entry(sig, at, "fill_buy", raw, d["order_sol"], d["order_usd"], d["vault"]))
        elif raw > 0:
            kind = "swap_buy" if (d["sol"] < -1e-4 or d["usd"] < -0.01) else "transfer_in"
            out.append(Entry(sig, at, kind, raw, max(-d["sol"], 0.0), max(-d["usd"], 0.0)))
        elif raw < 0:
            kind = "swap_sell" if (d["sol"] > 1e-4 or d["usd"] > 0.01) else "transfer_out"
            out.append(Entry(sig, at, kind, -raw, max(d["sol"], 0.0), max(d["usd"], 0.0)))
    return out


def compare(p: Any, entries: list[Entry], balance: int | None, sol_usd: float) -> Report:
    """What the position booked vs the ledger. `p`: a LivePosition (or anything with its fields)."""
    r = Report(p.id, p.symbol or p.token_address[:6], p.token_address, p.status, entries)
    sigs_booked: dict[str, dict[str, Any]] = {}
    for f in p.fills or []:
        for s in [f.get("sig"), *(f.get("sigs") or [])]:
            if s:
                sigs_booked[s] = f
    if p.buy_signature:
        sigs_booked.setdefault(p.buy_signature, {"side": "buy"})
    r.booked = {"tokens_raw": int(p.tokens_raw or 0), "tokens_bought_raw": int(p.tokens_bought_raw or 0),
                "cost_usd": round(p.cost_usd or 0.0, 2), "proceeds_usd": round(p.proceeds_usd or 0.0, 2),
                "pnl_usd": None if p.pnl_usd is None else round(p.pnl_usd, 2), "exit_reason": p.exit_reason}
    usd = lambda e: e.usd + e.sol * sol_usd                      # noqa: E731
    bought = [e for e in entries if e.kind in ("swap_buy", "fill_buy")]
    sold = [e for e in entries if e.kind in ("swap_sell", "fill_sell")]
    parked = sum(-e.tokens_raw for e in entries if e.kind == "deposit") - \
        sum(e.tokens_raw for e in entries if e.kind == "cancel") - sum(e.tokens_raw for e in entries if e.kind == "fill_sell")
    r.chain = {"wallet_balance_raw": balance, "in_open_order_raw": max(parked, 0),
               "bought_raw": sum(e.tokens_raw for e in bought), "sold_raw": sum(e.tokens_raw for e in sold),
               "cost_usd": round(sum(usd(e) for e in bought), 2), "proceeds_usd": round(sum(usd(e) for e in sold), 2)}
    for e in bought:
        if e.sig not in sigs_booked:
            r.differences.append(f"{e.kind} {e.sig[:12]}… +{e.tokens_raw} raw for ${usd(e):,.2f} is not booked")
            r.proposed.append({"op": "add_buy_fill", "sig": e.sig, "tokens_raw": e.tokens_raw, "sol": e.sol,
                               "usd": round(usd(e), 6), "at": e.at,
                               "effect": {"tokens_raw": f"+{e.tokens_raw}", "tokens_bought_raw": f"+{e.tokens_raw}",
                                          "cost_usd": f"+{usd(e):.6f}"}})
    for e in entries:
        if e.kind == "deposit" and e.sig in sigs_booked and (sigs_booked[e.sig].get("side") or "").startswith("sell"):
            f = sigs_booked[e.sig]
            r.differences.append(f"deposit {e.sig[:12]}… into a Jupiter order was booked as a sale for "
                                 f"${float(f.get('usd') or 0):,.2f}")
            r.proposed.append({"op": "remove_sale", "sig": e.sig, "booked": f,
                               "why": "tokens moved into the order vault; the sale happens when the order fills"})
    for e in entries:
        if e.kind == "unverified_fill":
            r.differences.append(f"order-like fill {e.sig[:12]}… from {(e.peer or '?')[:8]}…: the owner never deposited "
                                 f"this token there, so it is not counted (possible spoof)")
    for e in sold:
        if e.sig not in sigs_booked:
            r.differences.append(f"{e.kind} {e.sig[:12]}… -{e.tokens_raw} raw for ${usd(e):,.2f} is not booked")
            r.proposed.append({"op": "add_sell_fill", "sig": e.sig, "tokens_raw": e.tokens_raw, "sol": e.sol,
                               "usd": round(usd(e), 6), "at": e.at})
    if r.proposed:
        cost = (p.cost_usd or 0.0) + sum(x["usd"] for x in r.proposed if x["op"] == "add_buy_fill")
        proceeds = (p.proceeds_usd or 0.0) - sum(float(x["booked"].get("usd") or 0) for x in r.proposed
                                                  if x["op"] == "remove_sale") \
            + sum(x["usd"] for x in r.proposed if x["op"] == "add_sell_fill")
        tokens = int(p.tokens_raw or 0) + sum(x["tokens_raw"] for x in r.proposed if x["op"] == "add_buy_fill")
        r.proposed.append({"op": "result", "cost_usd": round(cost, 2), "proceeds_usd": round(proceeds, 2),
                           "tokens_raw": tokens if p.status == "open" else 0,
                           "pnl_usd": round(proceeds - cost, 2) if p.status == "closed" else None})
    if p.status == "open" and balance is not None:
        want = int(p.tokens_raw or 0) + sum(x["tokens_raw"] for x in r.proposed if x["op"] == "add_buy_fill")
        if want != balance:
            r.differences.append(f"after the corrections the position would hold {want} raw, the wallet holds "
                                 f"{balance} (other holdings or transfers of this token)")
    return r


async def _run(position_ids: list[int], lookback_h: float) -> list[Report]:
    from app.config import get_settings
    from app.db import SessionLocal
    from app.live import _get
    from app.models import TradingAccount

    s = get_settings()
    reports: list[Report] = []
    async with SessionLocal() as session:
        if session.bind.dialect.name == "postgresql":
            await session.execute(text("SET TRANSACTION READ ONLY"))
        from app.models import LivePosition

        rows = (await session.execute(select(LivePosition).where(LivePosition.id.in_(position_ids)))).scalars().all()
        x = JupiterExecutor(s, live=False)            # no key: reads only
        try:
            sol_usd = await x.sol_price()
            for p in rows:
                acct = (await session.execute(select(TradingAccount.pubkey).where(
                    TradingAccount.name == (p.account or "main")))).scalar()
                if not acct:
                    print(f"position {p.id}: no wallet address for account {p.account}", file=sys.stderr)
                    continue
                x.pubkey = acct
                vaults = set(json.loads(await _get(session, f"jupvaults:{acct}") or "[]"))
                since = utc(p.opened_at) - timedelta(hours=lookback_h)
                hist = await x._wallet_history({p.token_address}, since)
                until = utc(p.closed_at) if p.closed_at else None
                if until:
                    hist = [(sg, d) for sg, d in hist if d["at"] <= until + timedelta(hours=2)]
                hist.sort(key=lambda h: h[1]["at"])
                touching = [(sg, d) for sg, d in hist if p.token_address in d["tokens"]
                            or p.token_address in (d.get("order_sales") or {})]
                bal = await x.token_balance(p.token_address) if p.status == "open" else None
                reports.append(compare(p, ledger(touching, p.token_address, vaults), bal, sol_usd))
        finally:
            await x.close()
        await session.rollback()
    return reports


def render(r: Report) -> str:
    lines = [f"#{r.position_id} {r.symbol} ({r.status})", f"  booked: {r.booked}", f"  chain:  {r.chain}",
             "  ledger:"]
    lines += [f"    {e.at[:19]} {e.kind:<12} {e.tokens_raw:>18} raw  sol {e.sol:.6f}  usd {e.usd:.6f}  {e.sig[:12]}…"
              for e in r.ledger]
    lines += ["  differences:"] + [f"    - {d}" for d in r.differences or ["none"]]
    lines += ["  proposed (NOT applied):"] + [f"    {json.dumps(p, default=str)}" for p in r.proposed or [{"op": "none"}]]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--position", type=int, action="append", required=True)
    ap.add_argument("--lookback-hours", type=float, default=48.0)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    reports = asyncio.run(_run(a.position, a.lookback_hours))
    if a.json:
        print(json.dumps([asdict(r) for r in reports], indent=1, default=str))
    else:
        print("\n\n".join(render(r) for r in reports))


if __name__ == "__main__":
    main()
