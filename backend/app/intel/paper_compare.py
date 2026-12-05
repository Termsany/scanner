"""V1 versus Alpha V2 shadow paper portfolios (research only; docs/intelligence/V1_V2_PAPER_SHADOW.md).

Two virtual portfolios replay the signals each system produced live, on the prices observed after each signal became
available, with identical capital, sizing, exits and execution costs:

  A  "A_v1"         V1's own signals            intel_signal_events strategy v1_baseline, decision signalled
  B  "B_v2"         Alpha V2 shadow candidates  strategy shadow:alpha_v2, decision signalled (CANDIDATE episodes)

Secondary (reported separately, never part of the primary comparison): "B_v2_exit", the same V2 signals with a
V2-specific exit policy.

Nothing here can trade. There is no wallet, key, signer, quote-to-swap call or RPC: the portfolios are the existing
deterministic simulator (app.intel.backtest) run over stored, point-in-time data. A "position" is a row in a report.

The rules are frozen in EXPERIMENT and identified by its hash: they were fixed before any comparison data was
collected, and a report states the hash it was computed with. Changing any rule makes a new experiment id.

Bias controls
* look-ahead: a fill uses the first observed price at or after (signal available + latency + entry delay). For V2
  the signal is available when its evaluation was stored (Av2Evaluation.available_at), not at the pass time it is
  stamped with; the event is moved to that time and earlier prices are dropped.
* survivorship: every signal in the window is loaded whatever happened to the token. A token with no prices after
  the signal cannot fill and is counted (`no_fill_price`), never dropped.
* unrealistic fills: size is capped at a share of pool liquidity, price impact grows with size / liquidity, fees,
  slippage, failed transactions and taxes are charged; a vanished pair returns 0.
* missing data is reported as missing: an engine without data is "unavailable" or "warming_up", never filled in.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import statistics
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from app.intel.backtest import (
    Backtester,
    BTEvent,
    EntryRule,
    ExecutionModel,
    ExitRule,
    PortfolioRule,
    StrategyConfig,
    summarize,
)
from app.intel.stats import portfolio_metrics, wilson

EXPERIMENT_ID = "v1v2-paper-001"

# ---- frozen rules ---------------------------------------------------------------------------------------------------
EXPERIMENT: dict[str, Any] = {
    "id": EXPERIMENT_ID,
    "chain": "solana",
    "portfolio": {"starting_equity_usd": 1000.0, "size_usd": 50.0, "max_positions": 5, "max_exposure_usd": 250.0,
                  # no daily-loss stop: the arms must not diverge because of a rule neither signal system owns
                  "max_daily_loss_usd": 1000.0, "duplicate_window_s": 6 * 3600},
    "execution": {"latency_s": 2.0, "entry_delay_s": 3.0, "exit_delay_s": 3.0, "dex_fee_bps": 25.0,
                  "priority_fee_usd": 0.01, "slippage_bps": 100.0, "impact_coeff": 1.0, "max_liquidity_frac": 0.02,
                  "fail_rate": 0.03, "apply_taxes": True, "fill_window_s": 300.0},
    "exit_primary": {"tp_pct": 50.0, "sl_pct": 20.0, "trail_pct": None, "trail_from_pct": 0.0,
                     "max_hold_s": 24 * 3600},
    "exit_v2_specific": {"tp_pct": 30.0, "sl_pct": 12.0, "trail_pct": 15.0, "trail_from_pct": 15.0,
                         "max_hold_s": 6 * 3600},
    "arms": {
        "A_v1": {"strategy_id": "v1_baseline", "exit": "exit_primary", "role": "primary"},
        "B_v2": {"strategy_id": "shadow:alpha_v2", "exit": "exit_primary", "role": "primary"},
        "B_v2_exit": {"strategy_id": "shadow:alpha_v2", "exit": "exit_v2_specific", "role": "secondary"},
    },
    "seed": 20261205,
    # outcome labels, fixed before data: a TRUE positive is a filled trade whose net PnL after every cost is > 0.
    # A FALSE positive is an accepted signal that filled and lost (net <= 0, including a pair that vanished) or
    # could not be traded at all (no price after the signal). Skips caused by the portfolio's own limits
    # (positions, exposure, duplicates) and failed entry transactions are neither: they say nothing about the signal.
    "labels": {"true_positive": "filled and net_pnl_usd > 0",
               "false_positive": "filled and net_pnl_usd <= 0 (a vanished pair closes at 0: dead_token), or no price "
                                 "within fill_window_s after the signal (no_fill_price: untradeable)",
               "not_labelled": "skipped by portfolio limits (max_positions, max_exposure, duplicate, daily_loss) "
                               "or a failed entry transaction (execution noise, not the signal)"},
    "score_buckets": [0, 50, 60, 70, 80, 90, 101],
    "match_window_s": 2 * 3600,
    # evidence thresholds for any comparative statement (Phase 9 sample-size review: ~330 independent outcomes per
    # arm for a 10-point difference near a 30 % hit rate). Below them a report says "insufficient evidence".
    "min_independent_per_arm": 330,
    "min_days": 7,
    "bootstrap": 2000,
}


def _canon(d: Any) -> str:
    return json.dumps(d, sort_keys=True, separators=(",", ":"))


EXPERIMENT_HASH = hashlib.sha256(_canon(EXPERIMENT).encode()).hexdigest()[:16]
# skip names as app.intel.backtest records them
PORTFOLIO_LIMIT_SKIPS = {"max_positions", "max_exposure", "duplicate", "daily_loss"}
UNTRADEABLE_SKIPS = {"no_fill_price"}


def arm_config(arm: str) -> StrategyConfig:
    a = EXPERIMENT["arms"][arm]
    return StrategyConfig(
        strategy_id=f"{EXPERIMENT_ID}:{arm}", version=EXPERIMENT_HASH,
        # selection is the signal system's own accept decision (signalled events), so no extra score threshold
        entry=EntryRule(strategy_ids=(a["strategy_id"],), min_score=-1e9, max_score=1e9,
                        chains=(EXPERIMENT["chain"],)),
        exit=ExitRule(**EXPERIMENT[a["exit"]]),
        portfolio=PortfolioRule(**EXPERIMENT["portfolio"]),
        execution=ExecutionModel(**EXPERIMENT["execution"]),
        seed=int(EXPERIMENT["seed"]),
    )


# ---- point-in-time availability -------------------------------------------------------------------------------------
def at_availability(e: BTEvent, available_at: datetime | None) -> tuple[BTEvent, float]:
    """Move an event to the moment its signal could first be acted on; drop any price before it. Returns the event
    and the availability lag in seconds (0 when the stamp already is the availability time)."""
    if available_at is None or available_at <= e.time:
        return e, 0.0
    path = tuple(p for p in e.path if p.ts > available_at)
    return replace(e, time=available_at, path=path), (available_at - e.time).total_seconds()


@dataclass(frozen=True)
class RegimePoint:
    at: datetime            # when the regime row became known (computed_at)
    bucket_start: datetime
    regime: str


def regime_at(points: list[RegimePoint], t: datetime) -> str:
    """The latest regime that was known at t (computed at or before t); 'UNAVAILABLE' if none."""
    known = [p for p in points if p.at <= t and p.bucket_start <= t]
    return max(known, key=lambda p: (p.bucket_start, p.at)).regime if known else "UNAVAILABLE"


# ---- per-trade measures ---------------------------------------------------------------------------------------------
def excursions(tr: Any, e: BTEvent) -> tuple[float | None, float | None]:
    """MFE / MAE in % of the entry price, from the observed path between entry and exit (inclusive)."""
    if tr.entry_price is None or not tr.entry_price or tr.entry_time is None:
        return None, None
    end = tr.exit_time or (e.path[-1].ts if e.path else tr.entry_time)
    hi, lo = [], []
    for p in e.path:
        if p.ts < tr.entry_time or p.ts > end or not p.present:
            continue
        hi.append(p.high if p.high is not None else p.price)
        lo.append(p.low if p.low is not None else p.price)
    hi = [x for x in hi if x is not None]
    lo = [x for x in lo if x is not None]
    if not hi or not lo:
        return None, None
    return (round((max(hi) / tr.entry_price - 1) * 100, 4), round((min(lo) / tr.entry_price - 1) * 100, 4))


def _pct(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    s = sorted(xs)
    return round(s[min(len(s) - 1, max(0, math.ceil(q * len(s)) - 1))], 4)


def _bucket(score: float | None) -> str:
    b = EXPERIMENT["score_buckets"]
    if score is None:
        return "no_score"
    for lo, hi in zip(b, b[1:]):
        if lo <= score < hi:
            return f"{lo}-{min(hi, 100)}"
    return "out_of_range"


def _icc(groups: list[list[int]]) -> float | None:
    from app.intel.alpha.readiness import icc_binary

    return icc_binary(groups)


def effective_n(token_of_trade: list[str], wins: list[int]) -> dict[str, Any]:
    """Trades on the same token are not independent. ESS = n / DEFF with DEFF = 1 + (m - 1) * ICC (m = mean trades per
    token, ICC of the win label within tokens). The number of distinct tokens is the conservative floor."""
    n = len(wins)
    by: dict[str, list[int]] = {}
    for t, w in zip(token_of_trade, wins):
        by.setdefault(t, []).append(w)
    k = len(by)
    if n == 0:
        return {"n": 0, "tokens": 0, "icc": None, "deff": None, "ess": 0.0, "ess_floor": 0}
    m = n / k
    icc = _icc(list(by.values()))
    deff = 1.0 + (m - 1.0) * (icc if icc is not None else 1.0)     # unknown ICC: assume full dependence
    return {"n": n, "tokens": k, "icc": None if icc is None else round(icc, 4), "deff": round(deff, 4),
            "ess": round(max(n / deff, float(k) if icc is None else 0.0), 2), "ess_floor": k}


def as_of_view(e: BTEvent, as_of: datetime | None) -> BTEvent:
    """The event as a report computed at `as_of` may see it: no price observed after as_of."""
    if as_of is None or not e.path or e.path[-1].ts <= as_of:
        return e
    return replace(e, path=tuple(p for p in e.path if p.ts <= as_of))


def _arm_report(arm: str, events: list[BTEvent], regimes: list[RegimePoint], avail_lag: dict[int, float],
                as_of: datetime | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    cfg = arm_config(arm)
    events = [as_of_view(e, as_of) for e in events]
    res = Backtester(cfg).run(events)
    summ = summarize(res, cfg)
    summ["portfolio"] = portfolio_metrics(res["equity_curve"], cfg.portfolio.starting_equity_usd)
    by_id = {e.id: e for e in events}
    rows: list[dict[str, Any]] = []
    tp = fp = 0
    for tr in res["trades"]:
        e = by_id.get(tr.event_id)
        if e is None:
            continue
        mfe, mae = excursions(tr, e) if tr.status == "filled" else (None, None)
        reason = tr.exit_reason or tr.reason
        label = None
        if tr.status == "filled" and tr.net_pnl_usd is not None:
            label = "TP" if tr.net_pnl_usd > 0 else "FP"
        elif tr.status in ("skipped", "failed") and reason in UNTRADEABLE_SKIPS:
            label = "FP"
        rows.append({
            "arm": arm, "event_id": tr.event_id, "token": tr.token, "signal_time": tr.signal_time,
            "available_lag_s": avail_lag.get(tr.event_id, 0.0), "score": e.score, "bucket": _bucket(e.score),
            "regime": regime_at(regimes, e.time), "status": tr.status, "reason": reason,
            "entry_time": tr.entry_time, "entry_price": tr.entry_price, "exit_time": tr.exit_time,
            "exit_price": tr.exit_price, "size_usd": tr.size_usd, "filled_frac": tr.filled_frac,
            "net_pnl_usd": tr.net_pnl_usd, "gross_pnl_usd": tr.gross_pnl_usd,
            "net_pct": (tr.net_pnl_usd / tr.size_usd * 100) if tr.net_pnl_usd is not None and tr.size_usd else None,
            "entry_latency_s": (tr.entry_time - e.time).total_seconds() if tr.entry_time else None,
            "mfe_pct": mfe, "mae_pct": mae, "label": label,
            # still open at as_of: the simulator marks it at the last price it may see (unrealized), and its label
            # is provisional until it closes
            "open": tr.status == "filled" and (reason == "end_of_data" or (
                as_of is not None and tr.exit_time is not None and tr.exit_time > as_of)),
        })
    for r in rows:                         # labels count only once the outcome is final (closed or untradeable)
        if r["open"]:
            r["label"] = None
        tp += r["label"] == "TP"
        fp += r["label"] == "FP"
    filled = [r for r in rows if r["status"] == "filled"]
    closed = [r for r in filled if not r["open"]]
    lat = [r["entry_latency_s"] for r in filled if r["entry_latency_s"] is not None]
    labelled = tp + fp
    ess = effective_n([r["token"] for r in filled], [1 if (r["net_pnl_usd"] or 0) > 0 else 0 for r in filled])

    def group(key: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for g in sorted({r[key] for r in filled}, key=str):
            rs = [r for r in filled if r[key] == g]
            pn = [r["net_pnl_usd"] for r in rs if r["net_pnl_usd"] is not None]
            wins = sum(1 for x in pn if x > 0)
            out[str(g)] = {"n": len(rs), "win_rate": round(wins / len(pn), 4) if pn else None,
                           "win_rate_ci": wilson(wins, len(pn)) if pn else None,
                           "net_usd": round(sum(pn), 4), "mean_net_pct": round(statistics.fmean(
                               [r["net_pct"] for r in rs if r["net_pct"] is not None]), 4) if pn else None}
        return out

    report = {
        "arm": arm, "role": EXPERIMENT["arms"][arm]["role"], "strategy_id": EXPERIMENT["arms"][arm]["strategy_id"],
        "config_hash": cfg.config_hash, "signals_in": len(events),
        "trades_opened": len(filled), "trades_closed": len(closed), "trades_open_marked": len(filled) - len(closed),
        "failed_tx": summ["n_failed"], "skipped": summ["skipped"],
        "win_rate": summ["net"]["win_rate"], "win_rate_ci": summ["net"]["win_rate_ci"],
        "net_total_usd": summ["net"]["total_usd"], "net_total_incl_failed_usd": summ["net"]["total_usd_incl_failed"],
        "realized_net_usd": round(sum(r["net_pnl_usd"] or 0.0 for r in closed), 4),
        "unrealized_net_usd": round(sum(r["net_pnl_usd"] or 0.0 for r in filled if r["open"]), 4),
        "net_return_pct_of_capital": round((summ["final_equity_usd"] / cfg.portfolio.starting_equity_usd - 1) * 100, 4),
        "profit_factor": summ["net"]["profit_factor"], "expectancy_usd": summ["net"]["expectancy_usd"],
        "mean_net_pct": summ["net"]["mean_pct"], "mean_net_pct_ci": summ["net"]["mean_pct_ci"],
        "max_drawdown_usd": summ["net"]["max_drawdown_usd"],
        "max_drawdown_pct": summ["portfolio"].get("max_drawdown_pct"), "final_equity_usd": summ["final_equity_usd"],
        "gross_total_usd": summ["gross"]["total_usd"],
        "entry_latency_s": {"p50": _pct(lat, 0.5), "p95": _pct(lat, 0.95)},
        "availability_lag_s": {"p50": _pct(list(avail_lag.values()), 0.5),
                               "p95": _pct(list(avail_lag.values()), 0.95)},
        "mfe_pct": {"p50": _pct([r["mfe_pct"] for r in filled if r["mfe_pct"] is not None], 0.5)},
        "mae_pct": {"p50": _pct([r["mae_pct"] for r in filled if r["mae_pct"] is not None], 0.5)},
        "false_positive_rate": round(fp / labelled, 4) if labelled else None,
        "false_positive_ci": wilson(fp, labelled) if labelled else None, "labelled": labelled,
        "by_score_bucket": group("bucket"), "by_regime": group("regime"),
        "exit_reasons": summ["exit_reasons"], "ambiguous_bars": summ["n_ambiguous_bars"],
        "partial_fills": summ["n_partial"], "effective_sample": ess,
        "equity_curve": [(t.isoformat(), round(v, 4)) for t, v in res["equity_curve"]],
    }
    return report, rows


def _cluster_boot_diff(a: list[dict[str, Any]], b: list[dict[str, Any]], n_boot: int, seed: int
                       ) -> tuple[float, float] | None:
    """95 % CI of mean(net % of B) - mean(net % of A), resampling tokens (clusters), not trades."""
    def clusters(rows: list[dict[str, Any]]) -> list[list[float]]:
        by: dict[str, list[float]] = {}
        for r in rows:
            if r["status"] == "filled" and r["net_pct"] is not None:
                by.setdefault(r["token"], []).append(r["net_pct"])
        return list(by.values())

    ca, cb = clusters(a), clusters(b)
    if len(ca) < 2 or len(cb) < 2:
        return None
    rng = random.Random(seed)
    diffs = []
    for _ in range(n_boot):
        sa = [x for c in (rng.choice(ca) for _ in ca) for x in c]
        sb = [x for c in (rng.choice(cb) for _ in cb) for x in c]
        diffs.append(statistics.fmean(sb) - statistics.fmean(sa))
    diffs.sort()
    return round(diffs[int(0.025 * n_boot)], 4), round(diffs[int(0.975 * n_boot) - 1], 4)


def matched(rows_a: list[dict[str, Any]], rows_b: list[dict[str, Any]]) -> dict[str, Any]:
    """Matched opportunities: tokens both systems accepted within match_window_s of each other (first signal per
    token per arm). Discovery coverage: tokens only one system accepted."""
    w = EXPERIMENT["match_window_s"]

    def first(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for r in sorted(rows, key=lambda r: r["signal_time"]):
            out.setdefault(r["token"], r)
        return out

    fa, fb = first(rows_a), first(rows_b)
    both = sorted(set(fa) & set(fb))
    pairs, leads, diffs = 0, [], []
    for t in both:
        ra, rb = fa[t], fb[t]
        lead = (ra["signal_time"] - rb["signal_time"]).total_seconds()    # > 0: V2 signalled first
        if abs(lead) > w:
            continue
        pairs += 1
        leads.append(lead)
        if ra["status"] == rb["status"] == "filled" and ra["net_pct"] is not None and rb["net_pct"] is not None:
            diffs.append(rb["net_pct"] - ra["net_pct"])
    return {
        "tokens_a": len(fa), "tokens_b": len(fb), "tokens_both": len(both), "matched_pairs": pairs,
        "only_a": len(set(fa) - set(fb)), "only_b": len(set(fb) - set(fa)),
        "v2_lead_s": {"p50": _pct(leads, 0.5)},
        "paired_filled": len(diffs), "paired_mean_diff_pct": round(statistics.fmean(diffs), 4) if diffs else None,
        "paired_b_better_share": round(sum(1 for d in diffs if d > 0) / len(diffs), 4) if diffs else None,
    }


def compare(events: dict[str, list[BTEvent]], regimes: list[RegimePoint], avail_lag: dict[str, dict[int, float]],
            *, days_observed: float, as_of: datetime | None = None) -> dict[str, Any]:
    """Pure: run every arm on its events and compare A with B. `events[arm]` must already be at availability time."""
    arms: dict[str, Any] = {}
    rows: dict[str, list[dict[str, Any]]] = {}
    for arm in EXPERIMENT["arms"]:
        arms[arm], rows[arm] = _arm_report(arm, events.get(arm, []), regimes, avail_lag.get(arm, {}), as_of)
    ea, eb = arms["A_v1"]["effective_sample"]["ess"], arms["B_v2"]["effective_sample"]["ess"]
    need, min_days = EXPERIMENT["min_independent_per_arm"], EXPERIMENT["min_days"]
    enough = ea >= need and eb >= need and days_observed >= min_days
    ci = _cluster_boot_diff(rows["A_v1"], rows["B_v2"], EXPERIMENT["bootstrap"], EXPERIMENT["seed"])
    if not enough:
        verdict = (f"insufficient evidence: effective samples A={ea:.0f}, B={eb:.0f} (need {need} each) over "
                   f"{days_observed:.1f} of at least {min_days} days. No comparative claim is made.")
    elif ci is None:
        verdict = "no comparison possible: too few filled trades in one arm"
    elif ci[0] > 0:
        verdict = f"B (V2) mean net return per trade above A; 95 % cluster-bootstrap CI of B-A [{ci[0]}, {ci[1]}] pts"
    elif ci[1] < 0:
        verdict = f"B (V2) mean net return per trade below A; 95 % cluster-bootstrap CI of B-A [{ci[0]}, {ci[1]}] pts"
    else:
        verdict = f"no difference established; 95 % cluster-bootstrap CI of B-A [{ci[0]}, {ci[1]}] pts includes 0"
    return {"arms": arms, "matched": matched(rows["A_v1"], rows["B_v2"]), "diff_mean_net_pct_ci": ci,
            "evidence_sufficient": enough, "verdict": verdict, "rows": rows}


# ---- warm-up / feature availability ---------------------------------------------------------------------------------
ENGINE_FIELDS = {
    "smart_money_v2": "smart_money_score",
    "early_discovery": "early_score",
    "entry_timing": "entry_score",
    "risk": "risk_score",
    "liquidity_execution": "liquidity_execution_score",
    "market_regime": "regime",
    "alpha_scoring_v2": "opportunity_score",
}


def engine_status(evals: list[dict[str, Any]], profile: str | None = None) -> dict[str, Any]:
    """Per engine: how often its output was present in the window's evaluations. available (< 20 % missing),
    warming_up (20-95 %), unavailable (> 95 %, or switched off by the research profile). Never inferred or filled."""
    from app.intel.guard import PARTIAL_PROFILES, PROFILE_SETTINGS

    n = len(evals)
    ps = PROFILE_SETTINGS.get(str(profile or "").lower(), {})
    off = set()
    if ps and not ps.get("intel_sm_enabled"):
        off.add("smart_money_v2")
    if ps and not ps.get("intel_early_enabled"):
        off.add("early_discovery")
    out: dict[str, Any] = {"evaluations": n, "profile": profile,
                           "partial": PARTIAL_PROFILES.get(str(profile or "").lower())}
    for eng, col in ENGINE_FIELDS.items():
        miss = sum(1 for e in evals if e.get(col) in (None, "", "UNKNOWN"))
        rate = round(miss / n, 4) if n else None
        if eng in off:
            state = "unavailable (off in profile)"
        elif rate is None:
            state = "no_evaluations"
        elif rate > 0.95:
            state = "unavailable"
        elif rate >= 0.2:
            state = "warming_up"
        else:
            state = "available"
        out[eng] = {"missing_rate": rate, "state": state}
    ex: dict[str, int] = {}
    for e in evals:
        k = str(e.get("execution_status") or "none")
        ex[k] = ex.get(k, 0) + 1
    out["execution_basis"] = ex
    dc = [float(e["data_confidence"]) for e in evals if e.get("data_confidence") is not None]
    out["data_confidence_p50"] = _pct(dc, 0.5)
    return out


# ---- database loading (research database only) ----------------------------------------------------------------------
async def load(session: Any, start: datetime, end: datetime) -> dict[str, Any]:
    """Everything one report needs, read point in time from the research database. Read-only."""
    from sqlalchemy import func, select

    from app.intel.alpha.models import Av2Evaluation, Av2Regime
    from app.intel.features import utc
    from app.intel.models import CandidateObservation, SignalEvent
    from app.intel.runner import load_events

    chain = EXPERIMENT["chain"]
    events: dict[str, list[BTEvent]] = {}
    lags: dict[str, dict[int, float]] = {}
    data: dict[str, Any] = {}
    loaded: dict[str, tuple[list[BTEvent], dict[str, int]]] = {}
    for sid in sorted({a["strategy_id"] for a in EXPERIMENT["arms"].values()}):
        ids = set((await session.execute(select(SignalEvent.id).where(
            SignalEvent.strategy_id == sid, SignalEvent.decision == "signalled", SignalEvent.chain == chain,
            SignalEvent.signal_time >= start, SignalEvent.signal_time < end))).scalars().all())
        evs, st = await load_events(session, strategy_ids=(sid,), start=start, end=end)
        evs = [e for e in evs if e.id in ids]
        avail: dict[int, datetime] = {}
        if sid.startswith("shadow:") and ids:
            for eid, at in (await session.execute(select(Av2Evaluation.population_event_id,
                                                         func.min(Av2Evaluation.available_at))
                                                  .where(Av2Evaluation.population_event_id.in_(list(ids)))
                                                  .group_by(Av2Evaluation.population_event_id))).all():
                avail[int(eid)] = utc(at)
        moved, lag = [], {}
        for e in evs:
            m, s = at_availability(e, avail.get(e.id))
            moved.append(m)
            lag[e.id] = s
        loaded[sid] = (moved, lag)
        data[sid] = {"signals": len(ids), "no_path": sum(1 for e in moved if not e.path),
                     "no_features": sum(1 for e in moved if e.features is None),
                     "lookahead_blocked": st.get("lookahead_blocked", 0),
                     "v2_without_availability": sum(1 for e in evs if sid.startswith("shadow:") and e.id not in avail)}
    for arm, a in EXPERIMENT["arms"].items():
        events[arm], lags[arm] = loaded[a["strategy_id"]]

    regimes = [RegimePoint(at=utc(r.computed_at), bucket_start=utc(r.bucket_start), regime=r.regime) for r in (
        await session.execute(select(Av2Regime).where(Av2Regime.chain == chain,
                                                      Av2Regime.bucket_start >= start - timedelta(days=1),
                                                      Av2Regime.bucket_start < end))).scalars().all()]
    v1_obs = dict((await session.execute(select(CandidateObservation.stage, func.count()).where(
        CandidateObservation.chain == chain, CandidateObservation.observed_at >= start,
        CandidateObservation.observed_at < end).group_by(CandidateObservation.stage))).all())
    v1_reasons = dict((await session.execute(select(CandidateObservation.reject_reason, func.count()).where(
        CandidateObservation.chain == chain, CandidateObservation.observed_at >= start,
        CandidateObservation.observed_at < end, CandidateObservation.reject_reason.is_not(None))
        .group_by(CandidateObservation.reject_reason).order_by(func.count().desc()).limit(10))).all())
    cols = [getattr(Av2Evaluation, c) for c in (*ENGINE_FIELDS.values(), "execution_status", "data_confidence",
                                                "decision")]
    evals = [dict(zip([c.key for c in cols], row)) for row in (await session.execute(select(*cols).where(
        Av2Evaluation.chain == chain, Av2Evaluation.as_of >= start, Av2Evaluation.as_of < end))).all()]
    v2_dec: dict[str, int] = {}
    for e in evals:
        v2_dec[e["decision"]] = v2_dec.get(e["decision"], 0) + 1
    return {"events": events, "lags": lags, "regimes": regimes, "data": data, "evals": evals,
            "candidates": {"v1_observations_by_stage": v1_obs, "v1_top_reject_reasons": v1_reasons,
                           "v1_signalled": data.get("v1_baseline", {}).get("signals", 0),
                           "v2_evaluations": len(evals), "v2_by_decision": v2_dec,
                           "v2_candidates": data.get("shadow:alpha_v2", {}).get("signals", 0)}}


def _partial(profile: str | None) -> str | None:
    from app.intel.guard import PARTIAL_PROFILES

    return PARTIAL_PROFILES.get(str(profile or "").lower())


async def report(session: Any, start: datetime, end: datetime, *, profile: str | None = None) -> dict[str, Any]:
    d = await load(session, start, end)
    days = max((end - start).total_seconds() / 86400.0, 0.0)
    cmp = compare(d["events"], d["regimes"], d["lags"], days_observed=days, as_of=end)
    rows = cmp.pop("rows")
    return {"experiment": EXPERIMENT_ID, "experiment_hash": EXPERIMENT_HASH, "rules": EXPERIMENT,
            "window": {"start": start.isoformat(), "end": end.isoformat(), "days": round(days, 3)},
            "research_only": True, "profile": profile,
            "partial_v2": _partial(profile),
            "candidates": d["candidates"], "data_completeness": d["data"],
            "engines": engine_status(d["evals"], profile), **cmp,
            "positions_open": [r for rs in rows.values() for r in rs if r["open"]],
            "trades": rows}


def markdown(r: dict[str, Any]) -> str:
    """A fixed-template daily report (no free text, no claims beyond the verdict rule)."""
    def f(x: Any) -> str:
        return "—" if x is None else (f"{x:.4g}" if isinstance(x, float) else str(x))

    a, b, c = (r["arms"][k] for k in ("A_v1", "B_v2", "B_v2_exit"))
    lines = [f"# {r['experiment']} daily report ({r['window']['end'][:10]})", "",
             f"Rules hash `{r['experiment_hash']}`. Window {r['window']['start']} → {r['window']['end']} "
             f"({r['window']['days']} days). Research only: virtual positions, no wallet, no transactions.", ""]
    if r.get("partial_v2"):
        lines += [f"**Partial V2:** {r['partial_v2']}.", ""]
    lines += [f"**Verdict:** {r['verdict']}", "",
              "| | A: V1 | B: V2 | B': V2 exits (secondary) |", "|---|---|---|---|"]
    for label, key in (("Signals", "signals_in"), ("Trades opened", "trades_opened"),
                       ("Trades closed", "trades_closed"), ("Win rate", "win_rate"),
                       ("Net PnL $", "net_total_usd"), ("Return on $1,000 %", "net_return_pct_of_capital"),
                       ("Profit factor", "profit_factor"), ("Expectancy $/trade", "expectancy_usd"),
                       ("Max drawdown %", "max_drawdown_pct"), ("False-positive rate", "false_positive_rate")):
        lines.append(f"| {label} | {f(a[key])} | {f(b[key])} | {f(c[key])} |")
    for label, key in (("Entry latency p50 s", "entry_latency_s"), ("MFE p50 %", "mfe_pct"),
                       ("MAE p50 %", "mae_pct")):
        lines.append(f"| {label} | {f(a[key]['p50'])} | {f(b[key]['p50'])} | {f(c[key]['p50'])} |")
    lines.append(f"| Effective sample (tokens floor) | {f(a['effective_sample']['ess'])} "
                 f"({a['effective_sample']['ess_floor']}) | {f(b['effective_sample']['ess'])} "
                 f"({b['effective_sample']['ess_floor']}) | {f(c['effective_sample']['ess'])} |")
    m = r["matched"]
    lines += ["", f"Matched opportunities: {m['matched_pairs']} pairs ({m['paired_filled']} both filled; paired mean "
              f"B−A {f(m['paired_mean_diff_pct'])} pts). Coverage: only V1 {m['only_a']}, only V2 {m['only_b']}, "
              f"both {m['tokens_both']}.", "", "Engines: " + ", ".join(
                  f"{k} {v['state']}" for k, v in r["engines"].items() if isinstance(v, dict) and "state" in v)]
    return "\n".join(lines) + "\n"
