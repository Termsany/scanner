"""Daily Telegram report: each Ethereum signal trader trade next to the same trade on paper (user's request 2026-12-12).

The trader runs the signal_eth_rt paper rule for real. Each of its closed trades is matched to the signal_eth_rt paper
trade on the same coin opened within MATCH_MINUTES, and the report shows both results and the gap: what real fills,
gas and quotes cost against the paper's model. The running totals count toward the REVIEW_TRADES review before the
trade size is raised.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from app.models import LivePosition, PaperPosition
from app.repository import utc

PAPER_STRATEGY = "signal_eth_rt"
MATCH_MINUTES = 15
REVIEW_TRADES = 50
CURSOR = "eth:report:day"
REASON = {"take_profit": "TP", "stop_loss": "SL", "max_hold": "time", "time": "time", "no_price": "no price",
          "no_market": "no market"}


def _pct(v: float | None) -> str:
    return "—" if v is None else f"{v:+.1f}%"


def _usd(v: float) -> str:
    return f"{'+' if v >= 0 else '−'}${abs(v):,.2f}"


async def _paper_match(session, p: LivePosition) -> PaperPosition | None:
    opened = utc(p.opened_at)
    window = timedelta(minutes=MATCH_MINUTES)
    rows = (await session.execute(select(PaperPosition).where(
        PaperPosition.strategy == PAPER_STRATEGY, func.lower(PaperPosition.token_address) == p.token_address.lower(),
        PaperPosition.entry_time >= opened - window, PaperPosition.entry_time <= opened + window))).scalars().all()
    return min(rows, key=lambda r: abs((utc(r.entry_time) - opened).total_seconds()), default=None)


async def compare(session, mode: str, account: str = "eth", since: datetime | None = None) -> list[dict[str, Any]]:
    """Closed trades of the trader (since `since`, oldest first), each with its paper twin's result where there is one."""
    q = select(LivePosition).where(LivePosition.account == account, LivePosition.mode == mode,
                                   LivePosition.status == "closed")
    if since is not None:
        q = q.where(LivePosition.closed_at >= since)
    out = []
    for p in (await session.execute(q.order_by(LivePosition.closed_at))).scalars().all():
        live_pct = p.pnl_usd / p.cost_usd * 100 if p.cost_usd and p.pnl_usd is not None else None
        twin = await _paper_match(session, p)
        paper_pct = twin.pnl_pct if twin is not None and twin.status == "closed" else None
        out.append({
            "id": p.id, "symbol": p.symbol, "pnl_usd": p.pnl_usd or 0.0, "live_pct": live_pct,
            "live_exit": p.exit_reason, "paper": None if twin is None else twin.status, "paper_pct": paper_pct,
            "paper_exit": twin.exit_reason if twin is not None else None,
            "gap": live_pct - paper_pct if live_pct is not None and paper_pct is not None else None,
        })
    return out


def _summary(rows: list[dict[str, Any]]) -> str:
    n = len(rows)
    pnl = sum(r["pnl_usd"] for r in rows)
    wins = sum(1 for r in rows if r["pnl_usd"] > 0)
    matched = [r for r in rows if r["gap"] is not None]
    line = f"{n} trades · {_usd(pnl)} · {wins}/{n} won" if n else "no trades"
    if matched:
        live = sum(r["live_pct"] for r in matched) / len(matched)
        paper = sum(r["paper_pct"] for r in matched) / len(matched)
        line += (f"\nmatched with paper: {len(matched)} · avg live {_pct(live)} vs paper {_pct(paper)} "
                 f"(gap {live - paper:+.1f} pts)")
    return line


async def daily_report(session, mode: str, now: datetime, account: str = "eth") -> str:
    """The report text: the last 24 h trade by trade, then the totals since the start."""
    day = await compare(session, mode, account, since=now - timedelta(hours=24))
    every = await compare(session, mode, account)
    open_n = (await session.execute(select(func.count(LivePosition.id)).where(
        LivePosition.account == account, LivePosition.mode == mode, LivePosition.status == "open"))).scalar() or 0
    head = f"[eth{' dry' if mode == 'dry' else ''}] 📊 Daily report: live vs paper ({PAPER_STRATEGY})"
    lines = [head, "", "Last 24 h: " + _summary(day)]
    for r in day[-25:]:
        if r["paper"] is None:
            twin = "paper: no trade"
        elif r["paper"] != "closed":
            twin = "paper: still open"
        else:
            twin = f"paper {_pct(r['paper_pct'])} {REASON.get(r['paper_exit'], r['paper_exit'] or '')}".rstrip()
            twin += f" · gap {r['gap']:+.1f}" if r["gap"] is not None else ""
        lines.append(f"• ${r['symbol']}: live {_pct(r['live_pct'])} ({_usd(r['pnl_usd'])}) "
                     f"{REASON.get(r['live_exit'], r['live_exit'] or '')} · {twin}")
    if len(day) > 25:
        lines.append(f"… and {len(day) - 25} more")
    lines += ["", f"Since the start: {_summary(every)}",
              f"{min(len(every), REVIEW_TRADES)}/{REVIEW_TRADES} trades toward the size review · {open_n} open now"]
    return "\n".join(lines)
