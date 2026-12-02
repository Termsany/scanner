"""Statistics with sample sizes and confidence intervals, kept apart by level:

  signal level     classification of events against an outcome label (precision, recall where valid, FPR)
  trade level      one number per simulated trade (win rate, ROI, expectancy, profit factor, MFE/MAE)
  portfolio level  the equity curve (max drawdown, daily Sharpe / Sortino)

Bias controls: chronological train / validation / test split, walk-forward with purge and embargo, a test-set
guard that allows one final evaluation per strategy config, and simple baselines to compare against.
Small samples are reported as such: a ratio from fewer than MIN_N items carries `insufficient: true`.
"""

from __future__ import annotations

import math
import random
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable, Sequence, TypeVar

T = TypeVar("T")
MIN_N = 30
BOOT = 2000


def wilson(k: float, n: float, z: float = 1.96) -> tuple[float, float] | None:
    if n <= 0:
        return None
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return round(max(0.0, c - h), 6), round(min(1.0, c + h), 6)


def bootstrap_mean_ci(xs: Sequence[float], seed: int = 7, n_boot: int = BOOT) -> tuple[float, float] | None:
    if len(xs) < 2:
        return None
    rng = random.Random(seed)
    n = len(xs)
    means = sorted(sum(rng.choices(xs, k=n)) / n for _ in range(n_boot))
    return round(means[int(n_boot * 0.025)], 6), round(means[int(n_boot * 0.975) - 1], 6)


def max_drawdown(pnls: Iterable[float]) -> float:
    peak = cum = dd = 0.0
    for v in pnls:
        cum += v
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    return round(dd, 6)


def trade_metrics(returns_pct: Sequence[float], pnls_usd: Sequence[float | None], seed: int = 7) -> dict[str, Any]:
    """Per-trade stats. Sharpe / Sortino are per trade (not annualised) and only with >= MIN_N trades."""
    r = [x for x in returns_pct if x is not None and math.isfinite(x)]
    p = [x for x in pnls_usd if x is not None]
    n = len(r)
    out: dict[str, Any] = {"n": n, "insufficient": n < MIN_N}
    if n == 0:
        out.update(win_rate=None, win_rate_ci=None, mean_pct=None, mean_pct_ci=None, median_pct=None,
                   expectancy_usd=None, total_usd=0.0 if not p else round(sum(p), 6), profit_factor=None,
                   max_drawdown_usd=max_drawdown(p), sharpe_per_trade=None, sortino_per_trade=None)
        return out
    wins = sum(1 for x in r if x > 0)
    gains = sum(x for x in p if x > 0)
    losses = -sum(x for x in p if x < 0)
    sd = statistics.stdev(r) if n > 1 else 0.0
    down = [min(x, 0.0) for x in r]
    dd = math.sqrt(sum(x * x for x in down) / n)
    out.update(
        win_rate=round(wins / n, 6), win_rate_ci=wilson(wins, n), mean_pct=round(statistics.fmean(r), 6),
        mean_pct_ci=bootstrap_mean_ci(r, seed), median_pct=round(statistics.median(r), 6),
        expectancy_usd=round(statistics.fmean(p), 6) if p else None, total_usd=round(sum(p), 6),
        profit_factor=None if losses == 0 else round(gains / losses, 6), max_drawdown_usd=max_drawdown(p),
        sharpe_per_trade=round(statistics.fmean(r) / sd, 6) if n >= MIN_N and sd > 0 else None,
        sortino_per_trade=round(statistics.fmean(r) / dd, 6) if n >= MIN_N and dd > 0 else None,
    )
    return out


def portfolio_metrics(curve: Sequence[tuple[datetime, float]], start_equity: float) -> dict[str, Any]:
    """Daily returns from the equity curve; annualised (sqrt 365) Sharpe / Sortino only with >= 30 days."""
    if not curve:
        return {"days": 0, "total_return_pct": 0.0, "max_drawdown_pct": 0.0, "sharpe_daily_ann": None,
                "sortino_daily_ann": None}
    by_day: dict[str, float] = {}
    for t, eq in curve:
        by_day[t.date().isoformat()] = eq
    days = sorted(by_day)
    eqs = [start_equity] + [by_day[d] for d in days]
    rets = [(b / a - 1) for a, b in zip(eqs, eqs[1:]) if a > 0]
    peak, mdd = eqs[0], 0.0
    for v in eqs:
        peak = max(peak, v)
        mdd = max(mdd, (peak - v) / peak if peak > 0 else 0.0)
    out = {"days": len(days), "total_return_pct": round((eqs[-1] / start_equity - 1) * 100, 6),
           "max_drawdown_pct": round(mdd * 100, 6), "sharpe_daily_ann": None, "sortino_daily_ann": None}
    if len(rets) >= 30:
        sd = statistics.stdev(rets)
        dn = math.sqrt(sum(min(x, 0) ** 2 for x in rets) / len(rets))
        m = statistics.fmean(rets)
        out["sharpe_daily_ann"] = round(m / sd * math.sqrt(365), 6) if sd > 0 else None
        out["sortino_daily_ann"] = round(m / dn * math.sqrt(365), 6) if dn > 0 else None
    return out


def classification(items: Sequence[Any], predicted: Callable[[Any], bool], label: Callable[[Any], bool | None],
                   weight: Callable[[Any], float] = lambda _: 1.0, *, negatives_sampled: bool = True) -> dict[str, Any]:
    """Signal-level confusion matrix. Items with an unknown label (None) are excluded and counted.

    Recall and FPR need the negatives (non-predicted items) to be observed: with `negatives_sampled=False`
    they are reported as None (not valid), never estimated from the positives alone."""
    tp = fp = fn = tn = 0.0
    n_tp = n_fp = n_fn = n_tn = unknown = 0
    for it in items:
        y = label(it)
        if y is None:
            unknown += 1
            continue
        w = weight(it)
        if predicted(it):
            if y:
                tp += w
                n_tp += 1
            else:
                fp += w
                n_fp += 1
        elif y:
            fn += w
            n_fn += 1
        else:
            tn += w
            n_tn += 1
    n_pred = n_tp + n_fp
    out: dict[str, Any] = {"n_labelled": n_tp + n_fp + n_fn + n_tn, "n_unknown_label": unknown, "n_predicted": n_pred,
                           "counts": {"tp": n_tp, "fp": n_fp, "fn": n_fn, "tn": n_tn},
                           "precision": None, "precision_ci": None, "recall": None, "fpr": None,
                           "recall_valid": negatives_sampled, "insufficient": n_pred < MIN_N}
    if tp + fp > 0:
        out["precision"] = round(tp / (tp + fp), 6)
        out["precision_ci"] = wilson(n_tp, n_tp + n_fp)
    if negatives_sampled:
        if tp + fn > 0:
            out["recall"] = round(tp / (tp + fn), 6)
        if fp + tn > 0:
            out["fpr"] = round(fp / (fp + tn), 6)
    return out


def auc(scores: Sequence[float], labels: Sequence[bool]) -> float | None:
    """Rank AUC (Mann-Whitney), ties counted half."""
    pos = [s for s, y in zip(scores, labels) if y]
    neg = [s for s, y in zip(scores, labels) if not y]
    if not pos or not neg:
        return None
    order = sorted([(s, 1) for s in pos] + [(s, 0) for s in neg])
    ranks: list[float] = [0.0] * len(order)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and order[j + 1][0] == order[i][0]:
            j += 1
        for k in range(i, j + 1):
            ranks[k] = (i + j) / 2 + 1
        i = j + 1
    rp = sum(r for r, (_, y) in zip(ranks, order) if y)
    return round((rp - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg)), 6)


def spearman(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    pairs = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
    if len(pairs) < 3:
        return None

    def rank(v):
        idx = sorted(range(len(v)), key=lambda i: v[i])
        r = [0.0] * len(v)
        i = 0
        while i < len(idx):
            j = i
            while j + 1 < len(idx) and v[idx[j + 1]] == v[idx[i]]:
                j += 1
            for k in range(i, j + 1):
                r[idx[k]] = (i + j) / 2
            i = j + 1
        return r
    rx, ry = rank([p[0] for p in pairs]), rank([p[1] for p in pairs])
    mx, my = statistics.fmean(rx), statistics.fmean(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = math.sqrt(sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry))
    return None if den == 0 else round(num / den, 6)


# ---- splits ----------------------------------------------------------------------------------------------------
def chrono_split(items: Sequence[T], time_of: Callable[[T], datetime], fractions=(0.6, 0.2, 0.2),
                 embargo: timedelta = timedelta(0)) -> dict[str, list[T]]:
    """Train / validation / test by time, oldest first. `embargo` drops items right after each boundary."""
    s = sorted(items, key=time_of)
    n = len(s)
    a = int(n * fractions[0])
    b = int(n * (fractions[0] + fractions[1]))
    train, val, test = s[:a], s[a:b], s[b:]
    if embargo and train and val:
        cut = time_of(train[-1]) + embargo
        val = [x for x in val if time_of(x) > cut]
    if embargo and val and test:
        cut = time_of(val[-1]) + embargo
        test = [x for x in test if time_of(x) > cut]
    return {"train": train, "validation": val, "test": test}


@dataclass(frozen=True)
class Fold:
    train: list
    test: list
    test_start: datetime
    test_end: datetime
    purged: int


def walk_forward(items: Sequence[T], time_of: Callable[[T], datetime], *, train_days: float, test_days: float,
                 label_horizon: timedelta, embargo: timedelta = timedelta(0), anchored: bool = False) -> list[Fold]:
    """Rolling (or anchored) folds; train strictly before test.

    purge:   a train item whose label window [t, t + label_horizon] reaches into the test window is dropped
    embargo: the test window starts `embargo` after the train window ends (nothing is used from the gap)"""
    s = sorted(items, key=time_of)
    if not s:
        return []
    start, end = time_of(s[0]), time_of(s[-1])
    folds: list[Fold] = []
    tr_start = start
    tr_end = start + timedelta(days=train_days)
    while True:
        te_start = tr_end + embargo
        te_end = te_start + timedelta(days=test_days)
        if te_start > end:
            break
        raw = [x for x in s if tr_start <= time_of(x) < tr_end]
        train = [x for x in raw if time_of(x) + label_horizon < te_start]
        test = [x for x in s if te_start <= time_of(x) < te_end]
        folds.append(Fold(train=train, test=test, test_start=te_start, test_end=te_end, purged=len(raw) - len(train)))
        tr_end = te_end
        if not anchored:
            tr_start = tr_end - timedelta(days=train_days)
    return folds


class TestSetLocked(Exception):
    pass


def guard_test_split(split: str, *, final: bool, prior_test_runs: int) -> None:
    """No tuning on the test set: a test-split run must be declared final, and only one per strategy config."""
    if split != "test":
        return
    if not final:
        raise TestSetLocked("the test split is only for the final evaluation (set final=true)")
    if prior_test_runs > 0:
        raise TestSetLocked("this strategy config already had its final test evaluation")


def random_baseline(items: Sequence[T], k: int, seed: int) -> list[T]:
    """Same number of picks as the strategy, chosen at random from the same candidates (seeded)."""
    if k >= len(items):
        return list(items)
    return random.Random(seed).sample(list(items), k)
