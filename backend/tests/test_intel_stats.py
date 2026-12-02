"""Statistics and bias controls: CIs, classification validity, AUC, chronological splits, walk-forward with purge
and embargo, the test-set guard."""

from datetime import timedelta

import pytest

from app.intel.stats import (
    MIN_N,
    TestSetLocked as Locked,
    auc,
    bootstrap_mean_ci,
    chrono_split,
    classification,
    guard_test_split,
    max_drawdown,
    portfolio_metrics,
    random_baseline,
    spearman,
    trade_metrics,
    walk_forward,
    wilson,
)
from tests.intel_helpers import T0


def test_trade_metrics_and_small_samples():
    m = trade_metrics([10, -5, 20, -10], [10, -5, 20, -10])
    assert m["n"] == 4 and m["insufficient"] is True
    assert m["win_rate"] == 0.5 and m["profit_factor"] == pytest.approx(2.0) and m["expectancy_usd"] == 3.75
    assert m["sharpe_per_trade"] is None                   # under MIN_N: not reported
    assert max_drawdown([10, -5, -10, 20]) == 15
    big = trade_metrics([1.0, -1.0] * MIN_N, [1.0, -1.0] * MIN_N)
    assert big["insufficient"] is False and big["sharpe_per_trade"] is not None
    assert trade_metrics([], [])["win_rate"] is None


def test_confidence_intervals():
    lo, hi = wilson(50, 100)
    assert lo < 0.5 < hi and wilson(0, 0) is None
    assert bootstrap_mean_ci([1, 2, 3, 4], seed=1) == bootstrap_mean_ci([1, 2, 3, 4], seed=1)


def test_classification_never_estimates_recall_without_negatives():
    items = [(True, True), (True, False), (False, True), (False, False), (True, None)]
    c = classification(items, lambda x: x[0], lambda x: x[1])
    assert c["counts"] == {"tp": 1, "fp": 1, "fn": 1, "tn": 1} and c["n_unknown_label"] == 1
    assert c["precision"] == 0.5 and c["recall"] == 0.5 and c["fpr"] == 0.5
    c = classification(items, lambda x: x[0], lambda x: x[1], negatives_sampled=False)
    assert c["recall"] is None and c["fpr"] is None and c["recall_valid"] is False
    # weights: a sampled negative stands for 1/rate candidates
    w = classification([(True, True), (False, True)], lambda x: x[0], lambda x: x[1],
                       weight=lambda x: 1.0 if x[0] else 20.0)
    assert w["recall"] == pytest.approx(1 / 21, rel=1e-4)


def test_auc_and_spearman():
    assert auc([1, 2, 3, 4], [False, False, True, True]) == 1.0
    assert auc([1, 1], [True, False]) == 0.5
    assert auc([1, 2], [True, True]) is None
    assert spearman([1, 2, 3, 4], [10, 20, 30, 40]) == 1.0


def _items(n, step_h=1):
    return [T0 + timedelta(hours=i * step_h) for i in range(n)]


def test_chronological_split_with_embargo():
    s = chrono_split(_items(100), lambda t: t, embargo=timedelta(hours=3))
    assert max(s["train"]) < min(s["validation"]) and max(s["validation"]) < min(s["test"])
    assert min(s["validation"]) - max(s["train"]) > timedelta(hours=3)
    assert len(s["train"]) == 60


def test_walk_forward_purges_and_embargoes():
    items = _items(24 * 30)
    folds = walk_forward(items, lambda t: t, train_days=7, test_days=3, label_horizon=timedelta(hours=24),
                         embargo=timedelta(hours=12))
    assert len(folds) >= 5
    for f in folds:
        assert all(t + timedelta(hours=24) < f.test_start for t in f.train)      # purge: no label overlap
        assert f.test_start - max(f.train) > timedelta(hours=24)
        assert all(f.test_start <= t < f.test_end for t in f.test)
        assert f.purged > 0
    for a, b in zip(folds, folds[1:]):                                             # forward only
        assert a.test_end <= b.test_start


def test_test_split_is_locked_to_one_final_evaluation():
    guard_test_split("train", final=False, prior_test_runs=5)
    with pytest.raises(Locked):
        guard_test_split("test", final=False, prior_test_runs=0)
    guard_test_split("test", final=True, prior_test_runs=0)
    with pytest.raises(Locked):
        guard_test_split("test", final=True, prior_test_runs=1)


def test_portfolio_metrics_and_random_baseline():
    curve = [(T0 + timedelta(days=i), 1000 + 10 * i - (50 if i == 5 else 0)) for i in range(40)]
    p = portfolio_metrics(curve, 1000)
    assert p["days"] == 40 and p["max_drawdown_pct"] > 0 and p["sharpe_daily_ann"] is not None
    assert random_baseline(list(range(100)), 10, seed=3) == random_baseline(list(range(100)), 10, seed=3)
