"""Alpha ML V3 (Phase 10): point-in-time dataset, leakage refusal, walk-forward purge/embargo, models, the
readiness gate on training, and the registry that cannot promote. Pure Python: no database."""

import json
import random
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.intel.ml.dataset import FEATURES, LeakageError, build, check_leakage, read_jsonl, write_jsonl
from app.intel.ml.metrics import auc, precision_at_k
from app.intel.ml.models import LogisticModel, PriorBaseline
from app.intel.ml.registry import PromotionRefused, Registry
from app.intel.ml.splits import assert_no_overlap, split_final, walk_forward
from app.intel.ml.train import InsufficientData, evaluate_walk_forward, readiness, train_offline

T0 = datetime(2026, 9, 1, tzinfo=timezone.utc)
BACKEND = Path(__file__).resolve().parents[1]


def population(n_tokens: int, days: int, seed: int = 3, signal: bool = True, per_token: int = 1,
               status: str = "COMPLETE") -> list[dict]:
    """Synthetic population rows in the shape of app.api.research_alpha._population.

    The hidden rule: a hit is likely when smart money is high AND the round trip is cheap. The V2 prior
    (opportunity_score) sees only half of it, so a model that learns the interaction should rank better."""
    rng = random.Random(seed)
    rows = []
    for i in range(n_tokens):
        t = T0 + timedelta(days=days * i / n_tokens, minutes=rng.randint(0, 50))
        sm, cost = rng.uniform(0, 100), rng.uniform(0.5, 12)
        opp = min(100.0, max(0.0, 0.6 * sm + rng.gauss(0, 25)))
        logit = (0.06 * (sm - 50) - 0.45 * (cost - 6) - 1.2) if signal else -1.2
        hit = rng.random() < 1 / (1 + 2.718281828 ** -logit)
        regime = ("RISK_ON", "NEUTRAL", "RISK_OFF")[i % 3]
        for j in range(per_token):
            rows.append({"chain": "solana", "token": f"Tok{i:05d}", "time": t + timedelta(minutes=5 * j),
                         "weight": 1.0, "decision": "WATCH", "v1_score": rng.uniform(40, 90),
                         "v1_hard_fail": False, "security_known": True, "n_danger_risks": False,
                         "smart_money_score": sm, "early_score": None, "entry_class": "WAIT",
                         "entry_score": rng.uniform(0, 100), "opportunity_score": opp, "round_trip_cost_pct": cost,
                         "regime": regime, "feature_version": "av2f-1.1.0",
                         "outcomes": {"24h": {"status": status, "net_return_pct": 55.0 if hit else -20.0,
                                              "first_hit": {"t50_s20": "target" if hit else "stop"},
                                              "mfe_pct": 60.0, "mae_pct": -21.0}}})
    return rows


# ---- dataset ------------------------------------------------------------------------------------------------
def test_dataset_is_point_in_time_and_drops_unfinished_labels():
    rows = population(30, 10)
    rows[0]["outcomes"]["24h"]["status"] = "DATA_UNAVAILABLE"
    rows[1]["outcomes"] = {}
    ex, summary = build(rows)
    assert len(ex) == 28 and summary["skipped"] == {"no_complete_label": 2}
    for e in ex:
        assert set(e["x"]) == set(FEATURES)                      # the allow-list, nothing else
        assert "outcomes" not in e["x"] and "net_return_pct" not in e["x"]
        lag = datetime.fromisoformat(e["label_available_at"]) - datetime.fromisoformat(e["as_of"])
        assert lag == timedelta(hours=24)
    assert summary["hash"] and summary["horizon"] == "24h" and summary["hit_key"] == "t50_s20"


def test_leakage_is_refused_not_warned():
    ex, _ = build(population(10, 5))
    bad = json.loads(json.dumps(ex))
    bad[0]["x"]["net_return_pct"] = 12.0
    with pytest.raises(LeakageError):
        check_leakage(bad)
    bad = json.loads(json.dumps(ex))
    bad[0]["label_available_at"] = bad[0]["as_of"]
    with pytest.raises(LeakageError):
        check_leakage(bad)
    bad = json.loads(json.dumps(ex))
    bad[0]["x"]["regime"] = {"24h": "x"}
    with pytest.raises(LeakageError):
        check_leakage(bad)


def test_dataset_file_round_trip_and_tamper_check(tmp_path):
    ex, summary = build(population(40, 10))
    f = tmp_path / "ds.jsonl"
    write_jsonl(f, ex, summary)
    back, s2 = read_jsonl(f)
    assert back == ex and s2["hash"] == summary["hash"]
    lines = f.read_text(encoding="utf-8").splitlines()
    row = json.loads(lines[1])
    row["y"] = 1 - row["y"]                                       # someone edits a label after export
    lines[1] = json.dumps(row)
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(LeakageError, match="hash"):
        read_jsonl(f)


# ---- splits -------------------------------------------------------------------------------------------------
def test_final_split_keeps_tokens_whole_and_last():
    ex, _ = build(population(200, 30, per_token=3))
    dev, final, cut = split_final(ex)
    assert {e["key"] for e in dev}.isdisjoint({e["key"] for e in final})
    assert max(e["as_of"] for e in dev) < min(e["as_of"] for e in final) or not final
    assert 0.15 < len({e["key"] for e in final}) / 200 < 0.25


def test_walk_forward_purges_and_embargoes():
    ex, _ = build(population(300, 40, per_token=2))
    dev, _, _ = split_final(ex)
    folds = walk_forward(dev, folds=4, embargo=timedelta(hours=6))
    assert len(folds) == 4 and all(f["test"] for f in folds)
    for f in folds:
        assert_no_overlap(f)
        start = datetime.fromisoformat(f["test_start"])
        assert all(datetime.fromisoformat(e["label_available_at"]) <= start - timedelta(hours=6) for e in f["train"])
    assert sum(f["purged"] for f in folds) > 0                   # 24 h labels near each window were dropped
    sizes = [len(f["train"]) for f in folds]
    assert sizes == sorted(sizes)                                # expanding window


def test_assert_no_overlap_catches_a_leaky_fold():
    ex, _ = build(population(100, 20))
    f = walk_forward(ex, folds=2)[1]
    f["train"] = f["train"] + f["test"][:1]
    with pytest.raises(AssertionError):
        assert_no_overlap(f)


# ---- models -------------------------------------------------------------------------------------------------
def test_logistic_learns_the_interaction_and_round_trips():
    ex, _ = build(population(1500, 60))
    dev, final, _ = split_final(ex)
    m = LogisticModel().fit(dev)
    p = m.predict(final)
    y = [e["y"] for e in final]
    assert m.steps < 25                                           # Newton converged
    assert auc(p, y) > 0.8 > auc(PriorBaseline().predict(final), y)
    again = LogisticModel.from_dict(json.loads(json.dumps(m.to_dict()))).predict(final)
    assert max(abs(a - b) for a, b in zip(p, again)) < 1e-12
    assert LogisticModel().fit(dev).predict(final) == p          # deterministic


def test_metrics():
    assert auc([0.1, 0.9, 0.8, 0.2], [0, 1, 1, 0]) == 1.0
    assert auc([0.5, 0.5], [0, 1]) == 0.5
    assert auc([0.1, 0.2], [1, 1]) is None
    assert precision_at_k([0.9, 0.1, 0.8, 0.2], [1, 0, 0, 1], 2) == 0.5


def test_walk_forward_beats_prior_only_when_there_is_something_to_learn():
    ex, _ = build(population(1200, 60))
    wf = evaluate_walk_forward(split_final(ex)[0])
    assert wf["folds_evaluated"] == 4 and wf["beats_prior"] is True
    noise, _ = build(population(1200, 60, signal=False, seed=11))
    assert evaluate_walk_forward(split_final(noise)[0])["beats_prior"] is False


# ---- the readiness gate -------------------------------------------------------------------------------------
def test_training_refuses_insufficient_data(tmp_path):
    ex, summary = build(population(300, 20))
    reg = Registry(tmp_path / "reg")
    with pytest.raises(InsufficientData) as exc:
        train_offline(ex, summary, registry=reg)
    blockers = " ".join(exc.value.readiness["blockers"])
    assert "independent_labelled_tokens" in blockers and "span_days" in blockers
    assert reg.list() == []                                       # nothing registered


def test_ticks_without_available_at_block_training():
    ex, summary = build(population(1500, 70))
    summary["ticks_unknown_availability"] = 3
    r = readiness(ex, summary)
    assert r["status"] == "NOT_READY" and any("available_at" in b for b in r["blockers"])


def test_ready_data_trains_registers_and_cannot_promote(tmp_path):
    ex, summary = build(population(1500, 70))
    assert readiness(ex, summary)["status"] == "READY_FOR_OFFLINE_EXPERIMENT"
    reg = Registry(tmp_path / "reg")
    rec = train_offline(ex, summary, registry=reg)
    assert rec["status"] == "offline_candidate" and rec["id"] and "final_test" not in rec
    assert rec["dataset_hash"] == summary["hash"]
    assert [r["id"] for r in reg.list()] == [rec["id"]]
    assert reg.get(rec["id"])["model"]["kind"] == "logistic_l2"
    with pytest.raises(PromotionRefused):
        reg.promote(rec["id"], "shadow")
    with pytest.raises(PromotionRefused):
        reg.register({**rec, "readiness": {"status": "NOT_READY"}})
    with pytest.raises(ValueError):
        reg.register({**rec, "status": "live"})


# ---- offline use: standard library only, from the command line --------------------------------------------
def test_offline_cli_needs_no_database(tmp_path):
    ex, summary = build(population(200, 20))
    f = tmp_path / "ds.jsonl"
    write_jsonl(f, ex, summary)
    code = ("import sys, runpy; sys.argv=['x','train','--data',sys.argv[1],'--registry',sys.argv[2]];"
            "\ntry:\n    runpy.run_module('app.intel.ml', run_name='__main__')\nexcept SystemExit as e:\n"
            "    bad=[m for m in ('sqlalchemy','fastapi','httpx','redis') if m in sys.modules]\n"
            "    print('LOADED', bad); sys.exit(e.code)")
    r = subprocess.run([sys.executable, "-c", code, str(f), str(tmp_path / "reg")], cwd=BACKEND,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 2, r.stderr                            # NOT_READY
    assert '"reason": "NOT_READY"' in r.stdout and "LOADED []" in r.stdout


def test_ml_package_is_not_imported_by_trading_code():
    import ast

    app = BACKEND / "app"
    for path in app.rglob("*.py"):
        rel = path.relative_to(app).as_posix()
        if rel.startswith("intel/") or rel.startswith("api/research"):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            mods = ([a.name for a in node.names] if isinstance(node, ast.Import)
                    else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            assert not any(m.startswith("app.intel.ml") for m in mods), rel


# ---- review fixes: real availability times, deployer groups, purged final fit, weighted precision ------------
def test_decision_time_is_storage_time_and_label_time_is_when_the_outcome_was_written():
    rows = population(3, 1)
    rows[0]["available_at"] = rows[0]["time"] + timedelta(minutes=7)            # stored 7 min after as_of
    rows[1]["outcomes"]["24h"]["computed_at"] = rows[1]["time"] + timedelta(hours=30)   # outcome written late
    ex = {e["key"]: e for e in build(rows)[0]}
    e0, e1 = ex["solana:Tok00000"], ex["solana:Tok00001"]
    assert datetime.fromisoformat(e0["as_of"]) == rows[0]["time"] + timedelta(minutes=7)
    assert datetime.fromisoformat(e0["label_available_at"]) == rows[0]["time"] + timedelta(minutes=7, hours=24)
    assert datetime.fromisoformat(e1["label_available_at"]) == rows[1]["time"] + timedelta(hours=30)
    bad = json.loads(json.dumps(list(ex.values())))
    bad[0]["label_available_at"] = (datetime.fromisoformat(bad[0]["as_of"]) + timedelta(hours=2)).isoformat()
    with pytest.raises(LeakageError):                                         # sooner than the horizon allows
        check_leakage(bad)


def test_deployer_groups_never_straddle_a_split():
    rows = population(400, 40)
    for i, r in enumerate(rows):
        r["group"] = f"dep:solana:D{i % 25}"                                  # 25 serial deployers
    ex, _ = build(rows)
    dev, final, _ = split_final(ex)
    assert {e["group"] for e in dev}.isdisjoint({e["group"] for e in final})
    for f in walk_forward(dev, folds=3):
        assert_no_overlap(f)
        assert {e["group"] for e in f["train"]}.isdisjoint({e["group"] for e in f["test"]})


def test_final_fit_uses_only_labels_known_before_the_cut(tmp_path):
    ex, summary = build(population(1500, 70))
    rec = train_offline(ex, summary, registry=Registry(tmp_path / "reg"), open_final=True)
    dev, final, cut = split_final(ex)
    known = [e for e in dev if datetime.fromisoformat(e["label_available_at"]) <= cut - timedelta(hours=6)]
    assert rec["final_fit_rows"] == len(known) < len(dev)
    assert rec["final_test"]["n"] == len(final)


def test_precision_at_k_honours_sampling_weights():
    # two rows in the top 2: a hit (weight 1) and a sampled negative standing for 9 negatives
    assert precision_at_k([0.9, 0.8, 0.1], [1, 0, 1], 2, [1.0, 9.0, 1.0]) == 0.1
