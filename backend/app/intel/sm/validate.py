"""Quantitative validation of Smart Money V2 against V1. Research only; reports `insufficient` instead of numbers
when a group has fewer than MIN_N measured outcomes. Nothing here tunes a weight.

Units of evidence are correlated: several wallets buying one token share one outcome. Confidence intervals and the
difference between groups therefore use a token-cluster bootstrap (resample tokens, not entries), and every
comparison also reports how many distinct tokens and wallet clusters stand behind it.

Comparisons (each on the same measured entries / candidates, chronological):
  v1_vs_v2_selection        entries by V1-registry wallets vs by V2-eligible wallets (at entry time)
  quality_high_vs_low       V2 score at entry >= 60 vs < 50
  early_vs_late             entry within 60 min of the pool's creation vs later
  first_vs_repeat           a wallet's first buy of a token vs later buys
  raw_vs_copy               the wallet's own outcome vs the copy-adjusted outcome at the reference delay
  single_vs_multi           candidates with 1 independent qualified buyer vs >= 2 (token level)
  cluster_adjusted          ranking power (AUC / Spearman) of independent buyers vs raw buyer count
  recency_weighted          ranking power of the recency-weighted dimension vs the unweighted profitability
  sm_v2_vs_v1               ranking power of SM Score V2 vs V1's smart-money component on identical candidates
"""

from __future__ import annotations

import random
import statistics
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Callable, Sequence

from app.intel.stats import MIN_N, auc, max_drawdown, spearman, walk_forward, wilson

BOOT = 1000


def outcome(r: dict[str, Any], horizon: str) -> float | None:
    o = (r.get("outcomes") or {}).get(horizon) or {}
    return o.get("net_return_pct") if o.get("status") == "COMPLETE" else None


def token_bootstrap(rows: Sequence[dict[str, Any]], horizon: str, seed: int = 11) -> tuple[float, float] | None:
    by_tok: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        v = outcome(r, horizon)
        if v is not None:
            by_tok[r["token"]].append(v)
    toks = list(by_tok)
    if len(toks) < 2:
        return None
    rng = random.Random(seed)
    means = []
    for _ in range(BOOT):
        pick = [x for t in rng.choices(toks, k=len(toks)) for x in by_tok[t]]
        means.append(statistics.fmean(pick))
    means.sort()
    return round(means[int(BOOT * 0.025)], 4), round(means[int(BOOT * 0.975) - 1], 4)


def group_metrics(rows: Sequence[dict[str, Any]], horizon: str, hit_key: str = "t50_s20") -> dict[str, Any]:
    vals = [(r, outcome(r, horizon)) for r in rows]
    done = [(r, v) for r, v in vals if v is not None]
    xs = [v for _, v in done]
    n = len(xs)
    toks = {r["token"] for r, _ in done}
    clusters = {r.get("cluster") or r.get("wallet") for r, _ in done}
    hits = [((r["outcomes"][horizon].get("first_hit") or {}).get(hit_key)) for r, _ in done]
    known = [h for h in hits if h in ("target", "stop", "neither")]
    tgt = sum(1 for h in known if h == "target")
    gains, losses = sum(x for x in xs if x > 0), -sum(x for x in xs if x < 0)
    lat = [r["latency_s"] for r in rows if r.get("latency_s") is not None]
    ordered = [v for r, v in sorted(done, key=lambda rv: rv[0]["time"])]
    return {
        "n_entries": len(rows), "n_measured": n, "n_tokens": len(toks), "n_wallet_groups": len(clusters),
        "insufficient": n < MIN_N or len(toks) < MIN_N // 3,
        "precision_net_positive": round(sum(1 for x in xs if x > 0) / n, 4) if n else None,
        "precision_ci": wilson(sum(1 for x in xs if x > 0), n) if n else None,
        "target_before_stop": round(tgt / len(known), 4) if known else None,
        "ambiguous": sum(1 for h in hits if h == "ambiguous"),
        "net_expectancy_pct": round(statistics.fmean(xs), 4) if xs else None,
        "net_expectancy_ci_token_bootstrap": token_bootstrap(rows, horizon),
        "profit_factor": round(gains / losses, 4) if losses > 0 else None,
        "max_drawdown_pct_points": max_drawdown(ordered) if ordered else None,
        "coverage": round(n / len(rows), 4) if rows else None,
        "missing_or_unavailable": len(rows) - n,
        "median_detection_latency_s": round(statistics.median(lat), 2) if lat else None,
    }


def compare(rows: Sequence[dict[str, Any]], a: Callable[[dict], bool], b: Callable[[dict], bool], horizon: str,
            names: tuple[str, str]) -> dict[str, Any]:
    ra = [r for r in rows if a(r)]
    rb = [r for r in rows if b(r)]
    ga, gb = group_metrics(ra, horizon), group_metrics(rb, horizon)
    diff = None
    if not ga["insufficient"] and not gb["insufficient"]:
        diff = round(ga["net_expectancy_pct"] - gb["net_expectancy_pct"], 4)
    return {"groups": {names[0]: ga, names[1]: gb}, "difference_pct_points": diff,
            "verdict": "insufficient data" if diff is None else
            ("A higher" if ga["net_expectancy_ci_token_bootstrap"][0] > gb["net_expectancy_ci_token_bootstrap"][1]
             else "B higher" if gb["net_expectancy_ci_token_bootstrap"][0] > ga["net_expectancy_ci_token_bootstrap"][1]
             else "no clear difference")}


def ranking(rows: Sequence[dict[str, Any]], score: Callable[[dict], float | None], horizon: str) -> dict[str, Any]:
    pairs = [(score(r), outcome(r, horizon)) for r in rows]
    pairs = [(s, y) for s, y in pairs if s is not None and y is not None]
    n = len(pairs)
    return {"n": n, "insufficient": n < MIN_N,
            "auc_net_positive": auc([s for s, _ in pairs], [y > 0 for _, y in pairs]) if n >= MIN_N else None,
            "spearman": spearman([s for s, _ in pairs], [y for _, y in pairs]) if n >= MIN_N else None}


def by_dimension(rows: Sequence[dict[str, Any]], horizon: str) -> dict[str, dict[str, Any]]:
    from app.intel.report import dims

    out: dict[str, dict[str, Any]] = {}
    for name in ("chain", "token_age", "liquidity", "market_regime"):
        groups: dict[str, list] = defaultdict(list)
        for r in rows:
            groups[dims({"chain": r["chain"], "features": r.get("features"), "regime": r.get("regime")})[name]].append(r)
        out[name] = {g: group_metrics(rs, horizon) for g, rs in sorted(groups.items())}
    return out


def chronological(rows: Sequence[dict[str, Any]], rule: Callable[[dict], bool], horizon: str,
                  label_horizon: timedelta) -> dict[str, Any]:
    """Walk-forward stability of a fixed rule: the rule's group metrics in each later test window (purged,
    embargoed). Rules here are not fitted, so the folds measure whether the effect holds over time."""
    folds = walk_forward(rows, lambda r: r["time"], train_days=14, test_days=7, label_horizon=label_horizon,
                         embargo=label_horizon)
    out = []
    for f in folds:
        sel = [r for r in f.test if rule(r)]
        g = group_metrics(sel, horizon)
        out.append({"test_start": f.test_start.isoformat(), "test_end": f.test_end.isoformat(),
                    "n": g["n_measured"], "net_expectancy_pct": g["net_expectancy_pct"],
                    "insufficient": g["insufficient"], "purged": f.purged})
    return {"folds": out, "n_folds": len(out),
            "folds_with_data": sum(1 for x in out if not x["insufficient"])}


def evaluate(entries: Sequence[dict[str, Any]], candidates: Sequence[dict[str, Any]], horizon: str = "24h",
             label_horizon: timedelta = timedelta(hours=24)) -> dict[str, Any]:
    """entries: wallet-entry rows; candidates: token-score rows joined with the V1 research outcome."""
    rep: dict[str, Any] = {"horizon": horizon, "n_entries": len(entries), "n_candidates": len(candidates)}
    rep["v1_vs_v2_selection"] = compare(entries, lambda r: bool(r.get("eligible")), lambda r: bool(r.get("v1")),
                                        horizon, ("v2_eligible", "v1_registry"))
    rep["quality_high_vs_low"] = compare(entries, lambda r: (r.get("score") or 0) >= 60,
                                         lambda r: r.get("score") is not None and r["score"] < 50, horizon,
                                         ("score_ge_60", "score_lt_50"))
    rep["early_vs_late"] = compare(entries, lambda r: r.get("age_min") is not None and r["age_min"] <= 60,
                                   lambda r: r.get("age_min") is not None and r["age_min"] > 60, horizon,
                                   ("early_le_60m", "late_gt_60m"))
    rep["first_vs_repeat"] = compare(entries, lambda r: r.get("nth", 1) == 1, lambda r: r.get("nth", 1) > 1,
                                     horizon, ("first_buy", "repeat_buy"))
    copy_rows = [dict(r, outcomes={horizon: {"status": "COMPLETE", "net_return_pct": r["copy_pct"]}})
                 for r in entries if r.get("copy_pct") is not None]
    rep["raw_vs_copy"] = {"raw": group_metrics([r for r in entries if r.get("copy_pct") is not None], horizon),
                          "copy_adjusted": group_metrics(copy_rows, horizon)}
    rep["single_vs_multi"] = compare(candidates, lambda r: (r.get("independent") or 0) >= 2,
                                     lambda r: 0 < (r.get("independent") or 0) < 2, horizon,
                                     ("independent_ge_2", "single"))
    rep["cluster_adjusted"] = {"independent_buyers": ranking(candidates, lambda r: r.get("independent"), horizon),
                               "raw_buyer_count": ranking(candidates, lambda r: r.get("buyers"), horizon)}
    rep["recency_weighted"] = {"recent_dimension": ranking(entries, lambda r: r.get("dim_recent"), horizon),
                               "unweighted_profitability": ranking(entries, lambda r: r.get("dim_profit"), horizon)}
    rep["sm_v2_vs_v1"] = {"sm_v2": ranking(candidates, lambda r: r.get("v2"), horizon),
                          "v1_component": ranking(candidates, lambda r: r.get("v1"), horizon)}
    rep["by_dimension"] = by_dimension(entries, horizon)
    rep["walk_forward_v2_eligible"] = chronological(entries, lambda r: bool(r.get("eligible")), horizon,
                                                    label_horizon)
    rep["enough_data"] = not rep["v1_vs_v2_selection"]["groups"]["v2_eligible"]["insufficient"]
    return rep


async def load(session: Any, *, since: datetime | None = None, horizon: str = "24h") -> tuple[list, list]:
    from sqlalchemy import select

    from app.intel.features import utc
    from app.intel.models import FeatureSnapshot, IntelSignalOutcome, SignalEvent
    from app.intel.sm.models import SmTokenScore, SmWalletEntry, SmWalletMetrics

    q = select(SmWalletEntry)
    if since:
        q = q.where(SmWalletEntry.detected_at >= since)
    ents = (await session.execute(q.limit(200_000))).scalars().all()
    ev_ids = {e.signal_event_id for e in ents if e.signal_event_id}
    outs: dict[int, dict[str, Any]] = defaultdict(dict)
    ids = list(ev_ids)
    for i in range(0, len(ids), 500):
        for o in (await session.execute(select(IntelSignalOutcome).where(
                IntelSignalOutcome.signal_event_id.in_(ids[i:i + 500])))).scalars():
            outs[o.signal_event_id][o.horizon] = {"status": o.status, "net_return_pct": o.net_return_pct,
                                                  "first_hit": o.first_hit}
    snap_ids = list({e.feature_snapshot_id for e in ents if e.feature_snapshot_id})
    feats: dict[int, dict] = {}
    for i in range(0, len(snap_ids), 500):
        for sid, f in (await session.execute(select(FeatureSnapshot.id, FeatureSnapshot.features).where(
                FeatureSnapshot.id.in_(snap_ids[i:i + 500])))).all():
            feats[sid] = f
    dims_by: dict[tuple[str, str], dict] = {}
    for c, w, d, t in (await session.execute(select(SmWalletMetrics.chain, SmWalletMetrics.wallet,
                                                    SmWalletMetrics.dimensions, SmWalletMetrics.as_of))).all():
        dims_by.setdefault((c, w), {})[utc(t)] = d
    entries = []
    for e in ents:
        f = feats.get(e.feature_snapshot_id or -1) or {}
        det = utc(e.detected_at)
        dd = dims_by.get((e.chain, e.wallet), {})
        prior = [k for k in dd if k <= det]
        dm = dd[max(prior)] if prior else {}
        copy = (e.copy_outcomes or {}).get("reference_net_pct")
        entries.append({"token": e.token_address, "wallet": e.wallet, "cluster": e.cluster_key, "chain": e.chain,
                        "time": det, "eligible": e.eligible, "v1": e.v1_registry, "score": e.score_at_entry,
                        "nth": e.nth_entry, "age_min": f.get("token_age_minutes"), "features": f,
                        "latency_s": (det - utc(e.trade_time)).total_seconds() if e.trade_time else None,
                        "outcomes": outs.get(e.signal_event_id or -1, {}), "copy_pct": copy,
                        "dim_recent": (dm or {}).get("recent_performance"),
                        "dim_profit": (dm or {}).get("profitability")})
    # token level: SM V2 rows joined with the V1 events of the same feature snapshot
    ts = (await session.execute(select(SmTokenScore).limit(200_000))).scalars().all()
    sid = [t.feature_snapshot_id for t in ts if t.feature_snapshot_id]
    ev_by_snap: dict[int, int] = {}
    for i in range(0, len(sid), 500):
        for eid, s in (await session.execute(select(SignalEvent.id, SignalEvent.feature_snapshot_id).where(
                SignalEvent.feature_snapshot_id.in_(sid[i:i + 500]),
                SignalEvent.strategy_id.in_(("v1_baseline", "v1_research"))))).all():
            ev_by_snap.setdefault(s, eid)
    eids = list(set(ev_by_snap.values()))
    touts: dict[int, dict[str, Any]] = defaultdict(dict)
    for i in range(0, len(eids), 500):
        for o in (await session.execute(select(IntelSignalOutcome).where(
                IntelSignalOutcome.signal_event_id.in_(eids[i:i + 500])))).scalars():
            touts[o.signal_event_id][o.horizon] = {"status": o.status, "net_return_pct": o.net_return_pct,
                                                   "first_hit": o.first_hit}
    cands = []
    for t in ts:
        acc = t.accumulation or {}
        eid = ev_by_snap.get(t.feature_snapshot_id or -1)
        cands.append({"token": t.token_address, "chain": t.chain, "time": utc(t.observed_at), "v2": t.v2_score,
                      "v1": t.v1_points, "independent": acc.get("independent_buyers"),
                      "buyers": acc.get("qualified_buyers"), "outcomes": touts.get(eid or -1, {})})
    return entries, cands
