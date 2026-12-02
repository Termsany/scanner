"""Quantitative validation of the early-discovery research (section 19). Reports "insufficient" instead of numbers
whenever a group has fewer than MIN_N measured outcomes; nothing here tunes a weight or threshold.

Rows are shadow evaluations (intel_ed_token_scores) joined to their tracked research events (intel_signal_events,
strategy shadow:early_discovery_shadow, both signalled and rejected near-misses) and the outcome tracker's measured
outcomes. Outcomes come from DexScreener points (30 s resolution) after the fact; costs as in the outcome tracker.

Comparisons:
  discovery_lead          early detection vs the scanner's first market data for the same token (seconds)
  manipulation_filter     candidates above the score threshold: all vs those that passed the risk filter
  organic_vs_gross        ranking power of observed gross volume vs estimated organic volume
  independent_vs_raw      ranking power of independent buyer entities vs raw buyer wallets
  sm_v2_vs_combined       Smart Money V2 alone vs early score + SM V2 on the same tokens
  deployer                known-good deployer history vs no history vs risky history
  copyability_resolution  share of copy-delay results 1-20 s that are measurable (stream ticks) vs not
  ablation                ranking power of the early score with each component removed
  walk_forward            the shadow signal rule over purged, embargoed chronological test windows
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Sequence

from sqlalchemy import select

from app.intel.early.score import WEIGHTS
from app.intel.features import utc
from app.intel.sm.validate import chronological, compare, group_metrics, outcome, ranking
from app.intel.stats import MIN_N


def _organic(r: dict[str, Any]) -> float | None:
    v = (((r.get("risk") or {}).get("summary") or {}).get("volume") or {})
    return v.get("organic_estimate_lamports") if v.get("available") else None


def _gross(r: dict[str, Any]) -> float | None:
    v = (((r.get("risk") or {}).get("summary") or {}).get("volume") or {})
    return v.get("gross_lamports") if v.get("available") else None


def _fb(r: dict[str, Any], *path: str) -> Any:
    x: Any = r.get("first_buyers") or {}
    for p in path:
        x = (x or {}).get(p) if isinstance(x, dict) else None
    return x


def ablate(r: dict[str, Any], drop: str) -> float | None:
    comps = ((r.get("early") or {}).get("components") or {})
    avail = {k: v for k, v in comps.items() if v is not None and k != drop and k in WEIGHTS}
    w = sum(WEIGHTS[k] for k in avail)
    return sum(WEIGHTS[k] * v for k, v in avail.items()) / w if w >= 0.5 else None


def evaluate(rows: Sequence[dict[str, Any]], horizon: str = "24h", label_horizon: timedelta = timedelta(hours=24),
             leads: Sequence[float] = (), copy_stats: dict[str, Any] | None = None,
             min_score: float = 65.0) -> dict[str, Any]:
    measured = [r for r in rows if outcome(r, horizon) is not None]
    above = [r for r in rows if (r.get("early_score") or 0) >= min_score]
    sig = [r for r in rows if r["decision"] == "signal"]
    rej = [r for r in rows if r["decision"] != "signal"]
    miss = [r for r in rej if (outcome(r, horizon) or 0) >= 50]
    fp = [r for r in sig if outcome(r, horizon) is not None and outcome(r, horizon) <= 0]
    sig_m = [r for r in sig if outcome(r, horizon) is not None]
    mfe = [((r["outcomes"].get(horizon) or {}).get("mfe_pct")) for r in measured]
    mae = [((r["outcomes"].get(horizon) or {}).get("mae_pct")) for r in measured]
    sell = [((r["outcomes"].get(horizon) or {}).get("sellable")) for r in measured]
    both = [r for r in rows if r.get("sm_v2") is not None and r.get("early_score") is not None]
    return {
        "horizon": horizon, "n_rows": len(rows), "n_measured": len(measured), "min_n": MIN_N,
        "enough_data": len(measured) >= MIN_N,
        "signals": group_metrics(sig, horizon), "rejected": group_metrics(rej, horizon),
        "false_positive_rate": round(len(fp) / len(sig_m), 4) if len(sig_m) >= MIN_N else None,
        "missed_opportunities_ge_50pct": len(miss), "signal_coverage": round(len(sig) / len(rows), 4) if rows else None,
        "mfe_median_pct": round(statistics.median([x for x in mfe if x is not None]), 2)
        if len([x for x in mfe if x is not None]) >= MIN_N else None,
        "mae_median_pct": round(statistics.median([x for x in mae if x is not None]), 2)
        if len([x for x in mae if x is not None]) >= MIN_N else None,
        "execution_availability": round(sum(1 for x in sell if x) / len([x for x in sell if x is not None]), 4)
        if len([x for x in sell if x is not None]) >= MIN_N else None,
        "discovery_lead": {"n": len(leads), "median_s": round(statistics.median(leads), 2) if leads else None,
                           "p95_s": round(sorted(leads)[int(0.95 * (len(leads) - 1))], 2) if len(leads) >= 5 else None},
        "manipulation_filter": compare(above, lambda r: True, lambda r: r["decision"] == "signal", horizon,
                                       ("all_above_threshold", "passed_risk_filter")),
        "organic_vs_gross": {"gross": ranking(rows, _gross, horizon), "organic": ranking(rows, _organic, horizon)},
        "independent_vs_raw": {"raw_wallets": ranking(rows, lambda r: _fb(r, "independent", "wallets"), horizon),
                               "independent_entities": ranking(rows, lambda r: _fb(r, "independent", "entities"),
                                                               horizon)},
        "sm_v2_vs_combined": {"sm_v2": ranking(both, lambda r: r["sm_v2"], horizon),
                              "early_plus_sm_v2": ranking(both, lambda r: (r["sm_v2"] + r["early_score"]) / 2,
                                                          horizon)},
        "deployer": compare(rows, lambda r: (r.get("deployer") or {}).get("reputation") is not None
                            and r["deployer"]["reputation"] >= 50,
                            lambda r: (r.get("deployer") or {}).get("reputation") is None, horizon,
                            ("good_history", "no_history")),
        "copyability_resolution": copy_stats or {"available": False},
        "ablation": {"full": ranking(rows, lambda r: r.get("early_score"), horizon),
                     **{f"without_{k}": ranking(rows, lambda r, k=k: ablate(r, k), horizon) for k in WEIGHTS}},
        "walk_forward": chronological(rows, lambda r: r["decision"] == "signal", horizon, label_horizon),
        "note": "Shadow research. No improvement is claimed unless a comparison has enough data and its interval "
                "excludes zero; rejected near-misses are included so filtering can be judged.",
    }


async def load(session: Any, *, since: datetime | None = None, horizon: str = "24h", limit: int = 50_000
               ) -> list[dict[str, Any]]:
    from app.intel.early import SIGNAL_STRATEGY
    from app.intel.early.models import EdTokenScore as S
    from app.intel.models import IntelSignalOutcome as O, SignalEvent as E

    sid = f"shadow:{SIGNAL_STRATEGY[0]}"
    q = select(E.id, E.chain, E.token_address, E.signal_time).where(E.strategy_id == sid)
    if since is not None:
        q = q.where(E.signal_time >= since)
    evs = (await session.execute(q.order_by(E.signal_time).limit(limit))).all()
    if not evs:
        return []
    ids = [e[0] for e in evs]
    outs: dict[int, dict[str, Any]] = defaultdict(dict)
    for i in range(0, len(ids), 500):
        for o in (await session.execute(select(O).where(O.signal_event_id.in_(ids[i:i + 500])))).scalars().all():
            outs[o.signal_event_id][o.horizon] = {"status": o.status, "net_return_pct": o.net_return_pct,
                                                  "mfe_pct": o.mfe_pct, "mae_pct": o.mae_pct, "sellable": o.sellable,
                                                  "first_hit": o.first_hit}
    rows = []
    for eid, chain, tok, t in evs:
        sc = (await session.execute(select(S).where(S.chain == chain, S.token_address == tok, S.as_of == t)
                                    .limit(1))).scalar_one_or_none()
        if sc is None:
            continue
        rows.append({"id": eid, "chain": chain, "token": tok, "time": utc(t), "outcomes": outs.get(eid, {}),
                     "early_score": sc.early_score, "early": sc.early_components, "risk_score": sc.risk_score,
                     "risk": sc.risk, "decision": sc.decision, "reasons": sc.reasons, "sm_v2": sc.sm_v2_score,
                     "deployer": sc.deployer, "first_buyers": sc.first_buyers, "lifecycle": sc.lifecycle,
                     "features": None, "regime": None})
    return rows


async def discovery_leads(session: Any, since: datetime) -> list[float]:
    """Seconds by which the early feed saw a token before the scanner had market data for it."""
    from app.intel.early.models import EdEvent as E

    rows = (await session.execute(select(E.token_address, E.provider, E.detected_at).where(
        E.detected_at >= since, E.kind.in_(("TOKEN_CREATED", "POOL_CREATED"))))).all()
    first: dict[str, dict[str, datetime]] = defaultdict(dict)
    for tok, prov, det in rows:
        d = utc(det)
        cur = first[tok].get(prov)
        if cur is None or d < cur:
            first[tok][prov] = d
    out = []
    for f in first.values():
        if "dexscreener" in f:
            early = [v for k, v in f.items() if k != "dexscreener"]
            if early:
                out.append((f["dexscreener"] - min(early)).total_seconds())
    return out


async def copy_resolution(session: Any, limit: int = 5000) -> dict[str, Any]:
    from app.intel.sm.models import SmWalletEntry

    rows = (await session.execute(select(SmWalletEntry.copy_outcomes).where(SmWalletEntry.copy_outcomes.is_not(None))
                                  .order_by(SmWalletEntry.id.desc()).limit(limit))).scalars().all()
    n = len(rows)
    short_ok = sum(1 for r in rows if any(((r.get("delays") or {}).get(str(d)) or {}).get("status") == "ok"
                                          for d in (1, 3, 5, 10, 20)))
    return {"available": n > 0, "entries": n, "short_delay_measurable": short_ok,
            "share": round(short_ok / n, 4) if n else None,
            "note": "1-20 s delays are measurable only where stream ticks exist (else DexScreener 30 s points)"}
