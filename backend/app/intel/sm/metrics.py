"""Point-in-time wallet performance metrics from reconstructed campaigns.

Only closed campaigns with a fully known cost count as trades (unknown-cost positions are reported apart and never
as profit). `as_of` keeps only campaigns whose close was detectable by then (closed_detected_at <= as_of), so a
metric dated t uses nothing Sirb could not have known at t.
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Callable, Sequence

from app.intel.sm.reconstruct import Campaign, units
from app.intel.stats import bootstrap_mean_ci, wilson

MIN_TRADES = 10            # below this a wallet has no score (insufficient sample)
RECENT_DAYS = 14
EARLY_MINUTES = 60         # an entry within this long of the pool's creation is "early"
COPY_SIZE_LIQ_FRAC = 0.01  # a trade is copy-sized when its cost is <= 1 % of the pool's liquidity


def _pct(xs: Sequence[float], q: float) -> float | None:
    if not xs:
        return None
    s = sorted(xs)
    i = (len(s) - 1) * q
    lo, hi = math.floor(i), math.ceil(i)
    return round(s[lo] + (s[hi] - s[lo]) * (i - lo), 4)


def closed_known(campaigns: Sequence[Campaign], as_of: datetime) -> list[Campaign]:
    return sorted((c for c in campaigns if c.closed and c.known_cost and c.closed_detected_at is not None
                   and c.closed_detected_at <= as_of), key=lambda c: c.closed_at)


def _usd(c: Campaign, native_usd: Callable[[datetime], Decimal | None] | None) -> tuple[float | None, float | None]:
    """(pnl, cost) in USD: exact for USD-priced trades, lamports x the SOL price at the close otherwise."""
    if c.unit == "usd" and c.native_pieces == 0:
        return float(c.realized_pnl_usd), float(c.matched_cost_usd)
    px = native_usd(c.closed_at) if native_usd is not None and c.closed_at else None
    if c.unit == "native" and px is not None:
        return float(units(c.realized_pnl_native, 9) * px), float(units(c.matched_cost_native, 9) * px)
    return None, None


def wallet_metrics(campaigns: Sequence[Campaign], as_of: datetime, *,
                   context: dict[str, dict[str, Any]] | None = None,
                   copy: dict[str, Any] | None = None,
                   native_usd: Callable[[datetime], Decimal | None] | None = None) -> dict[str, Any]:
    """Metrics as of `as_of`.

    context: token -> {"pool_created_at": datetime|None, "entry_liquidity_usd": float|None,
                       "post_exit_peak_price": float|None, "later_return_pct": float|None}
             (each value must itself have been available by as_of; the caller guarantees it).
    copy:    copy-latency summary from copyability.copy_curve (optional)."""
    ctx = context or {}
    cs = closed_known(campaigns, as_of)
    rets = [c.return_pct for c in cs if c.return_pct is not None]
    valued = [(c, *_usd(c, native_usd)) for c in cs]
    usd = [(c, p, k) for c, p, k in valued if p is not None]
    pnls = [p for _, p, _ in usd]
    n = len(cs)
    wins_r = [r for r in rets if r > 0]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    net = sum(pnls)
    cost = sum(k for _, _, k in usd)
    open_known = [c for c in campaigns if not c.closed]
    unknown = [c for c in campaigns if c.closed and not c.known_cost
               and c.closed_detected_at is not None and c.closed_detected_at <= as_of]

    # max drawdown of the cumulative realized PnL, in USD and relative to the capital deployed
    peak = run = mdd = 0.0
    for p in pnls:
        run += p
        peak = max(peak, run)
        mdd = max(mdd, peak - run)

    # weekly consistency
    weeks: dict[str, float] = defaultdict(float)
    for c in cs:
        iso = c.closed_at.isocalendar()
        weeks[f"{iso[0]}-{iso[1]:02d}"] += c.return_pct or 0.0
    pos_weeks = sum(1 for v in weeks.values() if v > 0)

    recent = [c.return_pct for c in cs if c.closed_at >= as_of - timedelta(days=RECENT_DAYS)
              and c.return_pct is not None]

    # concentration: cost share per token (HHI) and the best trade's share of the gross profit
    by_tok: dict[str, float] = defaultdict(float)
    for c, _, k in usd:
        by_tok[c.token] += k
    hhi = sum((v / cost) ** 2 for v in by_tok.values()) if cost > 0 else None
    tokens = {c.token for c in cs}
    top_share = max(wins_r) / sum(wins_r) if wins_r else None
    best = max(pnls) if pnls else 0.0

    # early entries and their accuracy (later_return_pct > 0 = the entry was right)
    early, early_right = 0, 0
    exit_eff: list[float] = []
    liq_rets: list[float] = []
    for c in cs:
        x = ctx.get(c.token) or {}
        created = x.get("pool_created_at")
        if created is not None and (c.opened_at - created).total_seconds() <= EARLY_MINUTES * 60:
            early += 1
            early_right += int((c.return_pct or 0) > 0)
        peak_after = x.get("post_exit_peak_price")
        if peak_after and c.last_sell_price:
            exit_eff.append(min(1.0, float(c.last_sell_price) / float(peak_after)))
        liq = x.get("entry_liquidity_usd")
        size = float(c.entry_size_usd) if c.entry_size_usd is not None else None
        if liq and c.return_pct is not None and size is not None and size <= COPY_SIZE_LIQ_FRAC * float(liq):
            liq_rets.append(c.return_pct)

    holds = [c.hold_s / 60 for c in cs if c.hold_s is not None]
    rets_wo_best = sorted(rets)[:-1] if len(rets) > 1 else []
    m: dict[str, Any] = {
        "as_of": as_of.isoformat(),
        "closed_trades": n,
        "independent_tokens": len(tokens),
        "usd_valued_trades": len(usd),
        "insufficient": n < MIN_TRADES,
        "realized_net_pnl_usd": round(net, 2),
        "net_roi_pct": round(net / cost * 100, 4) if cost > 0 else None,
        "profit_factor": round(sum(wins) / -sum(losses), 4) if wins and losses and sum(losses) < 0 else None,
        "win_rate": round(len(wins_r) / len(rets), 4) if rets else None,
        "win_rate_ci": wilson(len(wins_r), len(rets)) if rets else None,
        "expectancy_pct": round(statistics.fmean(rets), 4) if rets else None,
        "expectancy_ci": bootstrap_mean_ci(rets) if len(rets) >= 2 else None,
        "expectancy_wo_best_pct": round(statistics.fmean(rets_wo_best), 4) if rets_wo_best else None,
        "avg_win_usd": round(statistics.fmean(wins), 2) if wins else None,
        "avg_loss_usd": round(statistics.fmean(losses), 2) if losses else None,
        "median_loss_pct": _pct([r for r in rets if r <= 0], 0.5),
        "max_drawdown_usd": round(mdd, 2),
        "max_drawdown_of_capital": round(mdd / cost, 4) if cost > 0 else None,
        "median_hold_min": round(statistics.median(holds), 2) if holds else None,
        "early_entries": early,
        "early_entry_accuracy": round(early_right / early, 4) if early else None,
        "exit_efficiency": round(statistics.fmean(exit_eff), 4) if exit_eff else None,
        "weeks_active": len(weeks),
        "positive_week_share": round(pos_weeks / len(weeks), 4) if len(weeks) >= 2 else None,
        "recent_trades": len(recent),
        "recent_expectancy_pct": round(statistics.fmean(recent), 4) if recent else None,
        "risk_concentration_hhi": round(hhi, 4) if hhi is not None else None,
        "largest_trade_share": round(top_share, 4) if top_share is not None else None,
        "net_without_best_usd": round(net - (best if best > 0 else 0.0), 2),
        "return_distribution": {"p10": _pct(rets, .1), "p25": _pct(rets, .25), "p50": _pct(rets, .5),
                                "p75": _pct(rets, .75), "p90": _pct(rets, .9)},
        "liquidity_adjusted_expectancy_pct": round(statistics.fmean(liq_rets), 4) if liq_rets else None,
        "liquidity_adjusted_trades": len(liq_rets),
        "copy_adjusted_expectancy_pct": (copy or {}).get("reference_mean_pct"),
        "copy_reference_delay_s": (copy or {}).get("reference_delay_s"),
        "open_positions": len(open_known),
        "unknown_cost_positions": len(unknown),
        "unknown_cost_proceeds_usd": round(float(sum((c.unknown_cost_proceeds_usd for c in unknown), Decimal(0))), 2),
        "first_trade_at": cs[0].opened_at.isoformat() if cs else None,
        "last_trade_at": cs[-1].closed_at.isoformat() if cs else None,
    }
    m["history_days"] = round((cs[-1].closed_at - cs[0].opened_at).total_seconds() / 86400, 2) if cs else 0.0
    return m


def trade_returns(campaigns: Sequence[Campaign], as_of: datetime) -> list[tuple[datetime, float]]:
    return [(c.closed_at, c.return_pct) for c in closed_known(campaigns, as_of) if c.return_pct is not None]
