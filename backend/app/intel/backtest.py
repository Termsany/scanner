"""Deterministic, event-driven backtester (simulation only: no order is ever sent).

One priority queue of timed events (signal, entry fill, price tick, exit fill) drives every position, so
portfolio rules (max positions, exposure, daily loss, duplicates) see the same order of events a live bot would.
Same inputs + same config + same seed -> identical trades and metrics (tests/test_intel_backtest.py).

Execution model (all configurable, docs/intelligence/BACKTESTING_METHODOLOGY.md)
  latency + entry/exit delay   fill at the first observed price at/after decision time + delays (never before)
  DEX fee, network + priority  per side; network/priority in USD per transaction (also paid by a failed one)
  slippage + price impact      impact = impact_coeff * size / liquidity (x2 for a constant-product pool)
  liquidity cap                fill at most max_liquidity_frac x liquidity; the rest is a partial fill
  failed transactions          seeded probability per attempt; a failed exit retries at the next price tick
  taxes                        buy/sell tax from the point-in-time security features, when known
  dead token                   the pair vanishes while open -> proceeds 0
Gross = price change only. Net = after every cost above. Both are always reported, separately.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import random
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from app.intel.outcomes import Point

DEFAULT_NETWORK_FEE_USD = {"solana": 0.002, "ethereum": 1.5, "base": 0.02, "bsc": 0.1}


@dataclass(frozen=True)
class ExecutionModel:
    latency_s: float = 2.0
    entry_delay_s: float = 3.0
    exit_delay_s: float = 3.0
    dex_fee_bps: float = 25.0
    priority_fee_usd: float = 0.01
    slippage_bps: float = 100.0
    impact_coeff: float = 1.0
    max_liquidity_frac: float = 0.02
    fail_rate: float = 0.03
    apply_taxes: bool = True
    fill_window_s: float = 300.0          # no price within this long after the decision -> entry expires
    cost_multiplier: float = 1.0          # sensitivity: scales fees, slippage, impact
    network_fee_usd: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_NETWORK_FEE_USD))


@dataclass(frozen=True)
class EntryRule:
    strategy_ids: tuple[str, ...] = ("v1_baseline", "v1_research")
    min_score: float = 75.0
    max_score: float = 100.0
    min_liquidity_usd: float | None = None
    max_token_age_minutes: float | None = None
    chains: tuple[str, ...] | None = None
    require_security: bool = False        # skip when the point-in-time security data is missing


@dataclass(frozen=True)
class ExitRule:
    tp_pct: float | None = 50.0
    sl_pct: float | None = 20.0           # positive number: exit at -20 %
    trail_pct: float | None = None        # exit when price falls this % from the peak...
    trail_from_pct: float = 0.0           # ...once the peak is at least this % above entry
    max_hold_s: float = 24 * 3600


@dataclass(frozen=True)
class PortfolioRule:
    size_usd: float = 100.0
    starting_equity_usd: float = 1_000.0
    max_positions: int = 5
    max_exposure_usd: float = 500.0
    max_daily_loss_usd: float = 100.0
    duplicate_window_s: float = 6 * 3600


@dataclass(frozen=True)
class StrategyConfig:
    strategy_id: str = "v1_baseline"
    version: str = "1.0.0"
    entry: EntryRule = EntryRule()
    exit: ExitRule = ExitRule()
    portfolio: PortfolioRule = PortfolioRule()
    execution: ExecutionModel = ExecutionModel()
    seed: int = 42

    def to_dict(self) -> dict[str, Any]:
        return json.loads(json.dumps(asdict(self), default=list))

    @property
    def config_hash(self) -> str:
        return hashlib.sha256(json.dumps(self.to_dict(), sort_keys=True).encode()).hexdigest()

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "StrategyConfig":
        def tup(x):
            return tuple(x) if isinstance(x, (list, tuple)) else x
        e = d.get("entry", {})
        entry = EntryRule(**{k: tup(v) for k, v in e.items()})
        ex = d.get("execution", {})
        return StrategyConfig(strategy_id=d.get("strategy_id", "v1_baseline"), version=d.get("version", "1.0.0"),
                              entry=entry, exit=ExitRule(**d.get("exit", {})),
                              portfolio=PortfolioRule(**d.get("portfolio", {})),
                              execution=ExecutionModel(**ex), seed=int(d.get("seed", 42)))


@dataclass(frozen=True)
class BTEvent:
    id: int
    time: datetime
    strategy_id: str
    chain: str
    token: str
    score: float | None
    entry_ref_price: float | None
    features: dict[str, Any] | None
    path: tuple[Point, ...]
    hard_fail: str | None = None


@dataclass
class Trade:
    seq: int
    event_id: int
    chain: str
    token: str
    signal_time: datetime
    status: str = "open"                   # open | filled | failed | skipped
    reason: str = ""
    entry_time: datetime | None = None
    entry_price: float | None = None       # observed market price at the fill
    size_usd: float = 0.0
    filled_frac: float = 0.0
    tokens: float = 0.0                    # after buy costs and tax
    tokens_gross: float = 0.0              # size / market price (no costs)
    entry_cost_usd: float = 0.0
    exit_time: datetime | None = None
    exit_price: float | None = None
    proceeds_usd: float = 0.0
    exit_cost_usd: float = 0.0
    peak: float = 0.0
    gross_pnl_usd: float | None = None
    net_pnl_usd: float | None = None
    exit_reason: str = ""
    ambiguous: bool = False
    exit_attempts: int = 0
    extra_fees_usd: float = 0.0            # fees of failed exit attempts

    def as_row(self) -> dict[str, Any]:
        return {"seq": self.seq, "signal_event_id": self.event_id, "chain": self.chain, "token_address": self.token,
                "signal_time": self.signal_time, "entry_time": self.entry_time, "exit_time": self.exit_time,
                "entry_price": self.entry_price, "exit_price": self.exit_price, "size_usd": self.size_usd,
                "filled_frac": self.filled_frac, "gross_pnl_usd": self.gross_pnl_usd,
                "net_pnl_usd": self.net_pnl_usd, "status": self.status,
                "exit_reason": self.exit_reason or self.reason,
                "costs": {"entry_usd": round(self.entry_cost_usd, 6), "exit_usd": round(self.exit_cost_usd, 6),
                          "ambiguous_bar": self.ambiguous, "exit_attempts": self.exit_attempts}}


def dataset_version(events: list[BTEvent]) -> str:
    h = hashlib.sha256()
    for e in sorted(events, key=lambda e: e.id):
        h.update(f"{e.id}|{e.time.isoformat()}|{e.entry_ref_price}|{len(e.path)}|"
                 f"{e.path[-1].ts.isoformat() if e.path else ''}".encode())
    return h.hexdigest()


def _sec(f: dict[str, Any] | None, k: str) -> Any:
    return (f or {}).get(k)


def _price_at_or_after(path: tuple[Point, ...], t: datetime, window_s: float) -> Point | None:
    for p in path:
        if p.ts >= t and p.present and p.price is not None:
            return p if (p.ts - t).total_seconds() <= window_s else None
    return None


def _vanished_after(path: tuple[Point, ...], t: datetime) -> datetime | None:
    tail = [p for p in path if p.ts > t]
    run = 0
    start = None
    for p in tail:
        if not p.present:
            run += 1
            start = start or p.ts
        else:
            run, start = 0, None
    return start if run >= 2 else None


class Backtester:
    def __init__(self, cfg: StrategyConfig) -> None:
        self.cfg = cfg
        self.rng = random.Random(cfg.seed)

    # ---- rules -------------------------------------------------------------------------------------------
    def wants(self, e: BTEvent) -> str | None:
        """None = enter; else why not (point-in-time fields only)."""
        r = self.cfg.entry
        if e.strategy_id not in r.strategy_ids:
            return "other_stream"
        if e.hard_fail:
            return "hard_fail"
        if e.score is None or not (r.min_score <= e.score <= r.max_score):
            return "score"
        if r.chains and e.chain not in r.chains:
            return "chain"
        liq = _sec(e.features, "liquidity_usd")
        if r.min_liquidity_usd is not None and (liq is None or liq < r.min_liquidity_usd):
            return "liquidity"
        age = _sec(e.features, "token_age_minutes")
        if r.max_token_age_minutes is not None and (age is None or age > r.max_token_age_minutes):
            return "age"
        if r.require_security and _sec(e.features, "security_providers") is None:
            return "no_security"
        return None

    def _fails(self) -> bool:
        return self.rng.random() < self.cfg.execution.fail_rate

    # ---- costs -------------------------------------------------------------------------------------------
    def _side_cost_frac(self, size: float, liq: float | None) -> float:
        x = self.cfg.execution
        impact = 0.0
        if liq and liq > 0:
            impact = x.impact_coeff * 2.0 * size / liq
        return (x.dex_fee_bps + x.slippage_bps) / 10_000 * x.cost_multiplier + impact * x.cost_multiplier

    def _fixed_fee(self, chain: str) -> float:
        x = self.cfg.execution
        return (x.network_fee_usd.get(chain, 0.05) + x.priority_fee_usd) * x.cost_multiplier

    # ---- run ---------------------------------------------------------------------------------------------
    def run(self, events: list[BTEvent]) -> dict[str, Any]:
        cfg, x, pr, ex = self.cfg, self.cfg.execution, self.cfg.portfolio, self.cfg.exit
        q: list[tuple[datetime, int, int, str, Any]] = []
        seq = 0

        def push(t: datetime, kind_rank: int, kind: str, payload: Any) -> None:
            nonlocal seq
            seq += 1
            heapq.heappush(q, (t, kind_rank, seq, kind, payload))

        for e in sorted(events, key=lambda e: (e.time, e.id)):
            push(e.time, 3, "signal", e)
        trades: list[Trade] = []
        open_pos: dict[int, tuple[Trade, BTEvent]] = {}
        last_entry: dict[tuple[str, str], datetime] = {}
        daily_pnl: dict[str, float] = {}
        skipped: dict[str, int] = {}
        equity_curve: list[tuple[datetime, float]] = []
        equity = pr.starting_equity_usd
        exposure = 0.0
        delay_in = timedelta(seconds=x.latency_s + x.entry_delay_s)
        delay_out = timedelta(seconds=x.latency_s + x.exit_delay_s)

        def skip(reason: str) -> None:
            skipped[reason] = skipped.get(reason, 0) + 1

        def close(tr: Trade, e: BTEvent, t: datetime, px: float | None, reason: str) -> None:
            nonlocal equity, exposure
            tr.exit_time, tr.exit_reason, tr.status = t, reason, "filled"
            if px is None or px <= 0:     # vanished: nothing to sell into
                tr.exit_price, tr.proceeds_usd = 0.0, 0.0
                tr.exit_cost_usd = 0.0
            else:
                tr.exit_price = px
                value = tr.tokens * px
                frac = self._side_cost_frac(value, _sec(e.features, "liquidity_usd"))
                tax = (_sec(e.features, "sell_tax") or 0.0) / 100 if x.apply_taxes else 0.0
                fee = self._fixed_fee(e.chain)
                tr.proceeds_usd = max(value * (1 - frac) * (1 - tax) - fee, 0.0)
                tr.exit_cost_usd = value - tr.proceeds_usd
            tr.exit_cost_usd += tr.extra_fees_usd
            tr.gross_pnl_usd = round(tr.tokens_gross * (tr.exit_price or 0.0) - tr.size_usd, 8)
            tr.net_pnl_usd = round(tr.proceeds_usd - tr.size_usd - tr.entry_cost_usd - tr.extra_fees_usd, 8)
            equity += tr.net_pnl_usd
            exposure -= tr.size_usd
            day = t.date().isoformat()
            daily_pnl[day] = daily_pnl.get(day, 0.0) + tr.net_pnl_usd
            equity_curve.append((t, equity))
            open_pos.pop(tr.seq, None)

        while q:
            t, _, _, kind, payload = heapq.heappop(q)
            if kind == "signal":
                e: BTEvent = payload
                why = self.wants(e)
                if why:
                    skip(why)
                    continue
                k = (e.chain, e.token)
                if any(oe.chain == e.chain and oe.token == e.token for _, oe in open_pos.values()) or (
                        k in last_entry and (t - last_entry[k]).total_seconds() < pr.duplicate_window_s):
                    skip("duplicate")
                    continue
                if len(open_pos) >= pr.max_positions:
                    skip("max_positions")
                    continue
                if exposure + pr.size_usd > pr.max_exposure_usd + 1e-9:
                    skip("max_exposure")
                    continue
                if daily_pnl.get(t.date().isoformat(), 0.0) <= -pr.max_daily_loss_usd:
                    skip("daily_loss")
                    continue
                tr = Trade(seq=len(trades) + 1, event_id=e.id, chain=e.chain, token=e.token, signal_time=e.time)
                trades.append(tr)
                last_entry[k] = t
                exposure += pr.size_usd       # reserved until the fill (or the failure) is known
                tr.size_usd = pr.size_usd
                push(t + delay_in, 1, "entry", (tr, e))
            elif kind == "entry":
                tr, e = payload
                p = _price_at_or_after(e.path, t, x.fill_window_s)
                if p is None:
                    tr.status, tr.reason = "skipped", "no_fill_price"
                    exposure -= tr.size_usd
                    tr.size_usd = 0.0
                    continue
                if self._fails():
                    tr.status, tr.reason = "failed", "entry_tx_failed"
                    fee = self._fixed_fee(e.chain)
                    tr.entry_cost_usd, tr.net_pnl_usd, tr.gross_pnl_usd = fee, -fee, 0.0
                    exposure -= tr.size_usd
                    tr.size_usd = 0.0
                    equity -= fee
                    day = t.date().isoformat()
                    daily_pnl[day] = daily_pnl.get(day, 0.0) - fee
                    continue
                liq = p.liquidity if p.liquidity is not None else _sec(e.features, "liquidity_usd")
                want = tr.size_usd
                size = min(want, x.max_liquidity_frac * liq) if liq else want
                exposure -= want - size
                tr.size_usd, tr.filled_frac = size, (size / want if want else 0.0)
                frac = self._side_cost_frac(size, liq)
                tax = (_sec(e.features, "buy_tax") or 0.0) / 100 if x.apply_taxes else 0.0
                fee = self._fixed_fee(e.chain)
                tr.entry_time, tr.entry_price, tr.peak = p.ts, p.price, p.price
                tr.tokens_gross = size / p.price
                tr.tokens = size * (1 - frac) * (1 - tax) / p.price
                tr.entry_cost_usd = fee
                open_pos[tr.seq] = (tr, e)
                deadline = p.ts + timedelta(seconds=ex.max_hold_s)
                for pt in e.path:
                    if p.ts < pt.ts <= deadline:
                        push(pt.end if pt.interval_s else pt.ts, 2, "tick", (tr, e, pt))
                push(deadline, 2, "expire", (tr, e))
            elif kind in ("tick", "expire"):
                tr, e = payload[0], payload[1]
                if tr.seq not in open_pos or tr.exit_reason:
                    continue
                if kind == "expire":
                    tr.exit_reason = "time"
                    push(t + delay_out, 0, "exit", (tr, e, None))
                    continue
                pt: Point = payload[2]
                gone = _vanished_after(e.path, tr.entry_time)
                if gone is not None and pt.ts >= gone:
                    close(tr, e, pt.ts, None, "dead_token")
                    continue
                if not pt.present or pt.price is None:
                    continue
                hi = pt.high if pt.high is not None else pt.price
                lo = pt.low if pt.low is not None else pt.price
                tp = tr.entry_price * (1 + ex.tp_pct / 100) if ex.tp_pct is not None else None
                sl = tr.entry_price * (1 - ex.sl_pct / 100) if ex.sl_pct is not None else None
                hit_tp = tp is not None and hi >= tp
                hit_sl = sl is not None and lo <= sl
                tr.peak = max(tr.peak, hi)
                trail_hit = False
                if ex.trail_pct is not None and tr.peak >= tr.entry_price * (1 + ex.trail_from_pct / 100):
                    trail_hit = lo <= tr.peak * (1 - ex.trail_pct / 100)
                if hit_tp and hit_sl:
                    tr.ambiguous = True          # same bar: assume the stop came first (conservative)
                    tr.exit_reason = "stop_loss"
                elif hit_sl:
                    tr.exit_reason = "stop_loss"
                elif hit_tp:
                    tr.exit_reason = "take_profit"
                elif trail_hit:
                    tr.exit_reason = "trailing_stop"
                if tr.exit_reason:
                    push(t + delay_out, 0, "exit", (tr, e, None))
            elif kind == "exit":
                tr, e, _ = payload
                if tr.seq not in open_pos:
                    continue
                tr.exit_attempts += 1
                gone = _vanished_after(e.path, tr.entry_time)
                if gone is not None and t >= gone:
                    close(tr, e, t, None, "dead_token")
                    continue
                if self._fails():
                    tr.extra_fees_usd += self._fixed_fee(e.chain)
                    nxt = next((p for p in e.path if p.ts > t), None)
                    if nxt is not None and tr.exit_attempts < 5:
                        push(nxt.ts + delay_out, 0, "exit", (tr, e, None))
                        continue
                p = _price_at_or_after(e.path, t, 10 * 86400)
                if p is None:   # no later price at all: last known price is all we have
                    last = [q_ for q_ in e.path if q_.ts <= t and q_.present and q_.price is not None]
                    close(tr, e, t, last[-1].price if last else None, tr.exit_reason + "_last_price")
                else:
                    close(tr, e, p.ts, p.price, tr.exit_reason)

        for tr, e in list(open_pos.values()):      # end of data: mark at the last price, say so
            last = [p for p in e.path if p.present and p.price is not None]
            close(tr, e, last[-1].ts if last else tr.entry_time, last[-1].price if last else None, "end_of_data")
        return {"trades": trades, "skipped": skipped, "equity_curve": equity_curve,
                "final_equity": equity, "events_in": len(events)}


def summarize(result: dict[str, Any], cfg: StrategyConfig) -> dict[str, Any]:
    from app.intel.stats import trade_metrics

    filled = [t for t in result["trades"] if t.status == "filled"]
    failed = [t for t in result["trades"] if t.status == "failed"]
    gross = trade_metrics([t.gross_pnl_usd / t.size_usd * 100 for t in filled if t.size_usd],
                          [t.gross_pnl_usd for t in filled], seed=cfg.seed)
    net = trade_metrics([t.net_pnl_usd / t.size_usd * 100 for t in filled if t.size_usd],
                        [t.net_pnl_usd for t in filled], seed=cfg.seed)
    net["failed_tx_fees_usd"] = round(sum(t.entry_cost_usd for t in failed), 6)
    net["total_usd_incl_failed"] = round((net["total_usd"] or 0.0) - net["failed_tx_fees_usd"], 6)
    reasons: dict[str, int] = {}
    for t in filled:
        reasons[t.exit_reason] = reasons.get(t.exit_reason, 0) + 1
    return {"simulated": True, "gross": gross, "net": net, "n_filled": len(filled), "n_failed": len(failed),
            "n_partial": sum(1 for t in filled if t.filled_frac < 0.999),
            "n_ambiguous_bars": sum(1 for t in filled if t.ambiguous), "exit_reasons": reasons,
            "skipped": result["skipped"], "final_equity_usd": round(result["final_equity"], 4),
            "starting_equity_usd": cfg.portfolio.starting_equity_usd}


def sensitivity(events: list[BTEvent], cfg: StrategyConfig,
                cost_mults: tuple[float, ...] = (0.0, 0.5, 1.0, 2.0, 3.0),
                latency_mults: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0)) -> dict[str, Any]:
    """Net results under scaled costs and scaled latency (same seed, so only the knob changes)."""
    out: dict[str, Any] = {"cost": [], "latency": []}
    for m in cost_mults:
        c = replace(cfg, execution=replace(cfg.execution, cost_multiplier=m))
        s = summarize(Backtester(c).run(events), c)
        out["cost"].append({"multiplier": m, "net_mean_pct": s["net"]["mean_pct"], "net_total_usd": s["net"]["total_usd"],
                            "n": s["net"]["n"]})
    for m in latency_mults:
        x = cfg.execution
        c = replace(cfg, execution=replace(x, latency_s=x.latency_s * m, entry_delay_s=x.entry_delay_s * m,
                                           exit_delay_s=x.exit_delay_s * m))
        s = summarize(Backtester(c).run(events), c)
        out["latency"].append({"multiplier": m, "net_mean_pct": s["net"]["mean_pct"],
                               "net_total_usd": s["net"]["total_usd"], "n": s["net"]["n"]})
    return out


ASSUMPTIONS = {
    "fills": "first observed price at/after decision + latency + delay; never the signal price itself",
    "same_bar_tp_sl": "a candle that crosses both TP and SL counts as a stop (conservative), flagged ambiguous",
    "price_impact": "impact_coeff * 2 * size / liquidity per side (constant-product approximation)",
    "partial_fills": "at most max_liquidity_frac of pool liquidity at entry",
    "failed_tx": "seeded Bernoulli(fail_rate) per attempt; fees paid; failed exits retry at the next tick (max 5)",
    "taxes": "buy/sell tax from point-in-time security features when known, else 0 (optimistic: flagged)",
    "dead_token": "pair vanished from the provider while open -> proceeds 0",
    "end_of_data": "positions still open when data ends are marked at the last price (exit_reason end_of_data)",
    "resolution": "path resolution = observation interval (1 min live capture, 15 min candles in backfill)",
}
