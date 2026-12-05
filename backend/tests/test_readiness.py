"""Phase 9 §15 / §17: sample-size review and ML readiness (NOT_READY unless the data is there)."""

import random
from datetime import datetime, timedelta, timezone

from app.intel.alpha import readiness as R

T0 = datetime(2026, 9, 1, tzinfo=timezone.utc)


def rows(n_tok, per_tok, p, *, days=90, regimes=("calm", "hot", "risk_off"), icc_strong=False, seed=1):
    rng = random.Random(seed)
    out = []
    for t in range(n_tok):
        base = rng.random() < p
        for j in range(per_tok):
            hit = base if icc_strong else rng.random() < p
            out.append({"chain": "solana", "token": f"T{t}", "time": T0 + timedelta(days=days * t / n_tok, minutes=j),
                        "regime": regimes[t % len(regimes)], "feature_version": "av2f-1.1.0",
                        "outcomes": {"24h": {"status": "COMPLETE", "net_return_pct": 0.0,
                                             "first_hit": {"t50_s20": "target" if hit else "stop"}}}})
    return out


def test_textbook_size_matches_phase7_order():
    n = R.n_two_proportions(0.30, 0.10)
    assert 340 <= n <= 380            # unpooled 2*(za+zb)^2 p(1-p)/d^2 gave ~330; pooled/unequal-variance is ~356
    assert R.n_two_proportions(0.05, 0.025) > 1000                  # rare events need far more
    assert R.n_two_proportions(0.3, 0.1, alpha=0.05 / 12) > n       # multiplicity
    assert R.n_two_proportions(0.95, 0.1) is None


def test_icc_and_design_effect():
    assert R.icc_binary([[1, 1, 1], [0, 0, 0], [1, 1, 1], [0, 0, 0]]) > 0.9
    assert R.icc_binary([[1]]) is None
    rv = R.sample_size_review(rows(200, 5, 0.1, icc_strong=True))
    assert rv["observed"]["design_effect"] > 4 and rv["observed"]["independent_tokens"] == 200
    k = str(rv["observed"]["hit_rate"])
    c = rv["by_rate"][k]["abs_10pt"]
    assert c["per_arm_rows_with_deff"] > c["per_arm_independent"]
    rv2 = R.sample_size_review(rows(200, 5, 0.1, seed=3))
    assert rv2["observed"]["design_effect"] < 2


def test_ml_readiness_not_ready_then_offline_only():
    r = R.ml_readiness([])
    assert r["status"] == "NOT_READY" and len(r["blockers"]) == len(R.REQUIREMENTS)
    r = R.ml_readiness(rows(300, 2, 0.3))
    assert r["status"] == "NOT_READY" and any("independent_labelled_tokens" in b for b in r["blockers"])
    big = rows(1500, 1, 0.3)
    r = R.ml_readiness(big)
    assert r["status"] == "READY_FOR_OFFLINE_EXPERIMENT", r["blockers"]
    assert "No model is trained" in r["never"]
    assert R.ml_readiness(big, pit={"ticks_unknown_availability": 5})["status"] == "NOT_READY"
