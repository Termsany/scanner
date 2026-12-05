"""Discovery latency: how early each source tells Sirb about a token, measured only where the timestamps allow.

Three measurements (all from intel_ed_events; nothing is estimated where a timestamp is missing):
  source_delay      detected_at - event_time, only for events whose event_time is chain block time or the
                    provider's own creation time (time_source chain | provider). PumpPortal gives no block time, so
                    its source delay is "not measurable" and reported as such.
  same_token_lag    for tokens seen by two or more sources: how far each source's first detection trails the
                    earliest source for the same token (lag 0 = it was first). This works without block times and
                    is the fair comparison between sources.
  internal_delay    ingested_at - detected_at: the research pipeline's own delay (tap -> database).
Percentiles: nearest-rank p50 / p95 / p99 with the sample size; fewer than 5 values -> percentiles are None.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime
from typing import Any, Iterable, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.intel.features import utc

DISCOVERY_KINDS = ("TOKEN_CREATED", "POOL_CREATED", "TOKEN_GRADUATED")


def pct(values: Sequence[float], q: float) -> float | None:
    xs = sorted(values)
    if len(xs) < 5:
        return None
    i = max(0, min(len(xs) - 1, math.ceil(q / 100 * len(xs)) - 1))
    return round(xs[i], 3)


def summary(values: Sequence[float]) -> dict[str, Any]:
    return {"n": len(values), "p50": pct(values, 50), "p95": pct(values, 95), "p99": pct(values, 99),
            "max": round(max(values), 3) if values else None}


def compute(rows: Iterable[tuple[str, str, str, datetime | None, str, datetime, datetime | None]]
            ) -> dict[str, Any]:
    """rows: (kind, token, provider, event_time, time_source, detected_at, ingested_at)."""
    source_delay: dict[str, list[float]] = defaultdict(list)
    internal: dict[str, list[float]] = defaultdict(list)
    first: dict[tuple[str, str], dict[str, datetime]] = defaultdict(dict)   # (kind, token) -> provider -> first
    unmeasurable: dict[str, int] = defaultdict(int)
    for kind, tok, prov, et, ts_src, det, ing in rows:
        det = utc(det)
        k = f"{prov}:{kind}"
        if et is not None and ts_src in ("chain", "provider"):
            d = (det - utc(et)).total_seconds()
            if d >= -5:                         # a clock skew beyond 5 s is a bad timestamp, not a negative delay
                source_delay[k].append(max(d, 0.0))
        else:
            unmeasurable[k] += 1
        if ing is not None:
            internal[prov].append(max((utc(ing) - det).total_seconds(), 0.0))
        f = first[(kind if kind != "POOL_CREATED" else "TOKEN_CREATED", tok)]
        if prov not in f or det < f[prov]:
            f[prov] = det
    lag: dict[str, list[float]] = defaultdict(list)
    first_count: dict[str, int] = defaultdict(int)
    pairs: dict[str, list[float]] = defaultdict(list)
    for (kind, _tok), f in first.items():
        if len(f) < 2:
            continue
        t0 = min(f.values())
        for p, t in f.items():
            lag[f"{p}:{kind}"].append((t - t0).total_seconds())
            if t == t0:
                first_count[f"{p}:{kind}"] += 1
        ps = sorted(f)
        for i, a in enumerate(ps):
            for b in ps[i + 1:]:
                pairs[f"{b} - {a} ({kind})"].append((f[b] - f[a]).total_seconds())
    return {
        "source_delay_s": {k: summary(v) for k, v in sorted(source_delay.items())},
        "source_delay_not_measurable": dict(sorted(unmeasurable.items())),
        "same_token_lag_s": {k: {**summary(v), "first_share": round(first_count[k] / len(v), 4) if v else None}
                             for k, v in sorted(lag.items())},
        "pairwise_s": {k: {**summary(v), "mean": round(sum(v) / len(v), 3) if v else None}
                       for k, v in sorted(pairs.items())},
        "internal_delay_s": {k: summary(v) for k, v in sorted(internal.items())},
        "note": "Same-token lag compares sources on identical tokens; source delay needs block / provider time.",
    }


async def report(session: AsyncSession, since: datetime, limit: int = 200_000) -> dict[str, Any]:
    from app.intel.early.models import EdEvent as E

    rows = (await session.execute(select(E.kind, E.token_address, E.provider, E.event_time, E.time_source,
                                         E.detected_at, E.ingested_at).where(
        E.kind.in_(DISCOVERY_KINDS), E.detected_at >= since).order_by(E.detected_at).limit(limit))).all()
    out = compute(rows)
    out["since"] = since.isoformat()
    out["events"] = len(rows)
    return out
