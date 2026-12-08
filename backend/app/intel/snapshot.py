"""Research snapshot for the dashboard (read-only, research side).

The research database is isolated from production on purpose: the production API never connects to it. Instead the
research host writes this snapshot to a file (deploy/research/research_snapshot.sh, every 15 minutes) and the
production API serves that file as-is (GET /api/research/snapshot). Data flows one way, research -> file -> dashboard;
nothing here writes a row, and nothing here can reach a trading executor.

Contents: the V1 vs Alpha V2 shadow paper comparison (app.intel.paper_compare) over the last `days`, with its open
positions and the trade rows that were filled or failed (skipped signals are counted, not listed), plus the Alpha V2
decision mix of the last 24 h.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select

SCHEMA = 1
MAX_TRADES_PER_ARM = 200
MAX_EQUITY_POINTS = 300


def _thin(points: list[Any], cap: int) -> list[Any]:
    if len(points) <= cap:
        return points
    step = len(points) / cap
    out = [points[int(i * step)] for i in range(cap)]
    out[-1] = points[-1]
    return out


def trim(report: dict[str, Any]) -> dict[str, Any]:
    """Keep the snapshot small: skipped rows become a count, equity curves are thinned, newest trades first."""
    rep = dict(report)
    rep.pop("rules", None)
    trades: dict[str, Any] = {}
    skipped: dict[str, int] = {}
    for arm, rows in (rep.get("trades") or {}).items():
        kept = [r for r in rows if r.get("status") != "skipped"]
        skipped[arm] = len(rows) - len(kept)
        kept.sort(key=lambda r: str(r.get("signal_time") or ""), reverse=True)
        trades[arm] = kept[:MAX_TRADES_PER_ARM]
    rep["trades"] = trades
    rep["skipped_signals"] = skipped
    arms = {}
    for arm, a in (rep.get("arms") or {}).items():
        a = dict(a)
        a["equity_curve"] = _thin(list(a.get("equity_curve") or []), MAX_EQUITY_POINTS)
        arms[arm] = a
    rep["arms"] = arms
    return rep


async def av2_decisions(session: Any, since: datetime) -> dict[str, int]:
    from app.intel.alpha.models import Av2Evaluation

    rows = (await session.execute(select(Av2Evaluation.decision, func.count()).where(Av2Evaluation.computed_at >= since)
                                  .group_by(Av2Evaluation.decision))).all()
    return {str(d): int(n) for d, n in rows}


async def build(session: Any, now: datetime, *, days: float = 7.0, profile: str | None = None,
                revision: str | None = None) -> dict[str, Any]:
    from app.intel import paper_compare as pc

    rep = await pc.report(session, now - timedelta(days=days), now, profile=profile)
    out = {"schema": SCHEMA, "generated_at": now.isoformat(), "revision": revision, "research_only": True,
           "simulated": True, "paper": trim(rep),
           "alpha_v2_decisions_24h": await av2_decisions(session, now - timedelta(hours=24))}
    await session.rollback()
    return out
