"""Smart Money V2: wallet graph, clustering (false positives, infrastructure, history), independent counting,
accumulation / distribution, Smart Money Score V2 and insider indicators."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from app.intel.sm.accumulation import WalletView, accumulation, sm_score_v2
from app.intel.sm.cluster import cluster, diff, pair_evidence
from app.intel.sm.graph import FANOUT_INFRA, build, coordination_edges, edges_at, transfer_edges
from app.intel.sm.insider import indicators, risk_level
from app.intel.sm.reconstruct import Movement
from app.intel.sm.registry import S
from tests.intel_helpers import T0


def mv(kind, wallet, t, token=None, cp=None, usd=None, raw=10**6, tx=None):
    return Movement(kind=kind, chain="solana", wallet=wallet, tx_hash=tx or f"{kind}-{wallet}-{t.isoformat()}-{token}",
                    leg=0, time=t, detected_at=t + timedelta(seconds=5), token=token, raw=raw, decimals=6,
                    quote_usd=None if usd is None else Decimal(str(usd)), counterparty=cp)


def test_edges_carry_type_time_source_confidence_and_evidence():
    es = build([mv("native_in", "B", T0, cp="A"), mv("transfer_in", "C", T0, token="TOK", cp="A")])
    kinds = {e.kind for e in es}
    assert kinds == {"funding", "direct_transfer"}
    for e in es:
        r = e.row()
        assert r["edge_key"] and r["confidence"] > 0 and r["available_at"] and r["source"] and r["evidence"]["tx"]


def test_exchange_like_funders_and_infrastructure_never_link_wallets():
    hub = [mv("native_in", f"W{i}", T0 + timedelta(seconds=i), cp="ExchangeHot") for i in range(FANOUT_INFRA + 5)]
    assert transfer_edges(hub, set()) == []                           # a funder of 55 wallets is infrastructure
    sys_prog = [mv("native_in", "W1", T0, cp="11111111111111111111111111111111")]
    assert build(sys_prog) == []
    cl = cluster(build(hub), T0 + timedelta(days=1))
    assert cl.clusters == []


def test_a_single_shared_funder_is_not_a_cluster_but_more_evidence_is():
    fund = [mv("native_in", "W1", T0, cp="F"), mv("native_in", "W2", T0, cp="F")]
    cl = cluster(build(fund), T0 + timedelta(days=1))
    assert cl.clusters == []                                           # shared funder alone: uncertain at most
    coord = []
    for i in range(4):                                                 # + same-minute buys on 4 tokens
        t = T0 + timedelta(hours=i)
        coord += [mv("buy", "W1", t, f"TOK{i}", usd=100), mv("buy", "W2", t + timedelta(seconds=20), f"TOK{i}", usd=95)]
    both = build(fund + coord)
    cl2 = cluster(both, T0 + timedelta(days=1))
    assert len(cl2.clusters) == 1 and cl2.clusters[0]["members"] == ["W1", "W2"]
    ev = cl2.clusters[0]["evidence"]["kinds"]
    assert "coordinated_entry" in ev and ("funding" in ev or "shared_funder" in ev)


def test_coincidental_overlap_on_few_tokens_is_not_coordination():
    ms = [mv("buy", "W1", T0, "TOK0"), mv("buy", "W2", T0 + timedelta(seconds=10), "TOK0"),
          mv("buy", "W1", T0 + timedelta(hours=1), "TOK1"), mv("buy", "W2", T0 + timedelta(hours=1, minutes=5), "TOK1")]
    assert coordination_edges(ms) == []


def test_historical_graph_never_uses_later_relationships():
    # repeated direct funding (3x) links on its own; twice is not enough (p = 0.75 < 0.8)
    early = [mv("native_in", "W2", T0 + timedelta(hours=h), cp="W1") for h in range(3)]
    later = [mv("native_in", "W3", T0 + timedelta(days=5, hours=h), cp="W1") for h in range(3)]
    es = build(early + later)
    assert len(edges_at(es, T0 + timedelta(days=1))) == 3
    assert cluster(build(early[:2]), T0 + timedelta(days=1)).clusters == []
    then = cluster(es, T0 + timedelta(days=1))
    now = cluster(es, T0 + timedelta(days=6))
    assert [c["members"] for c in then.clusters] == [["W1", "W2"]]   # W3 not known yet
    assert [c["members"] for c in now.clusters] == [["W1", "W2", "W3"]]
    ch = diff(then.clusters, now.clusters)
    assert list(ch.values())[0]["change"] == "grew_or_shrank"


def test_cluster_merge_and_split_history():
    a = [{"cluster_key": "A", "members": ["1", "2"]}, {"cluster_key": "B", "members": ["3", "4"]}]
    merged = [{"cluster_key": "M", "members": ["1", "2", "3", "4"]}]
    assert diff(a, merged)["M"] == {"change": "merge", "from": ["A", "B"]}
    split = [{"cluster_key": "X", "members": ["1"] + ["9"]}, {"cluster_key": "Y", "members": ["2", "8"]}]
    d = diff([{"cluster_key": "A", "members": ["1", "2"]}], split)
    assert all("A" in v.get("split_from", []) for v in d.values())


def test_independent_wallet_count_counts_a_cluster_once():
    ms = []
    for i in range(4):
        t = T0 + timedelta(hours=i)
        ms += [mv("buy", "W1", t, f"K{i}", usd=50), mv("buy", "W2", t + timedelta(seconds=5), f"K{i}", usd=50)]
    ms += [mv("native_in", "W1", T0, cp="F"), mv("native_in", "W2", T0, cp="F")]
    cl = cluster(build(ms), T0 + timedelta(days=1))
    assert cl.independent_count(["W1", "W2", "W3"]) == 2.0
    assert cl.independent_count([]) == 0.0
    pe = pair_evidence(build([mv("native_in", "W5", T0, cp="G"), mv("native_in", "W6", T0, cp="G")]))
    assert all(not p.linked for p in pe.values())


def test_accumulation_separates_distribution_and_caps_one_large_buy():
    t = T0 + timedelta(minutes=30)
    views = {"Q1": WalletView(S.QUALIFIED, 70, 0.5, 0.6), "Q2": WalletView(S.TRUSTED, 80, 0.7, 0.7),
             "N1": WalletView(S.OBSERVING, 90, 0.9, 0.9)}
    big = [mv("buy", "Q1", T0, "TOK", usd=1_000_000)]
    small = [mv("buy", "Q1", T0, "TOK", usd=4_000)]
    a_big = accumulation("TOK", big, t, views, None)
    a_small = accumulation("TOK", small, t, views, None)
    assert a_big["quality_weighted_accumulation"] < 1.5 * a_small["quality_weighted_accumulation"]
    flow = [mv("buy", "Q1", T0, "TOK", usd=100), mv("buy", "Q2", T0 + timedelta(minutes=12), "TOK", usd=100),
            mv("sell", "Q2", T0 + timedelta(minutes=20), "TOK", usd=150), mv("buy", "N1", T0, "TOK", usd=999)]
    acc = accumulation("TOK", flow, t, views, None, launch_at=T0 - timedelta(minutes=5))
    assert acc["qualified_buyers"] == 2 and acc["all_buyers"] == 3     # observing wallet not counted
    assert acc["qualified_sell_usd"] == 150 and acc["net_flow_usd"] == 50 and acc["selling_pressure"] == 0.4286
    assert acc["persistence_buckets"] == 2 and acc["entry_minutes_after_launch"]["min"] == 5.0
    future = accumulation("TOK", flow + [mv("buy", "Q2", t + timedelta(hours=1), "TOK", usd=1)], t, views, None)
    assert future["qualified_buy_count"] == acc["qualified_buy_count"]  # point in time
    sc = sm_score_v2(acc, views)
    assert 0 <= sc["score"] <= 100 and sc["calibrated"] is False
    assert set(sc["components"]) == {"wallet_quality", "independent_participation", "net_accumulation",
                                     "persistence", "copyability", "entry_freshness", "distribution_risk",
                                     "data_confidence"}
    none = sm_score_v2(accumulation("TOK", [], t, views, None), views, data_missing=True)
    assert none["score"] < sc["score"]


def test_insider_indicators_have_evidence_and_no_accusation():
    launch = T0
    edges = build([mv("native_in", "E1", T0 - timedelta(hours=1), cp="Dev"),
                   mv("native_in", "E2", T0 - timedelta(hours=1), cp="Dev")])
    ms = [mv("buy", "E1", T0 + timedelta(seconds=30), "TOK", raw=300), mv("buy", "E2", T0 + timedelta(seconds=40),
                                                                            "TOK", raw=200),
          mv("buy", "Late", T0 + timedelta(hours=2), "TOK", raw=10)]
    inds = indicators("TOK", ms, as_of=T0 + timedelta(hours=3), launch_at=launch, creator="Dev", supply_raw=1000,
                      edges=edges)
    names = {i.name: i for i in inds}
    assert names["creator_funded_early_buyers"].value == 2.0
    assert names["early_concentration"].value == 0.5
    assert all(i.reading and i.confidence in ("low", "medium", "high") for i in inds)
    assert risk_level(inds) in ("watch", "elevated")
    assert indicators("TOK", ms, as_of=T0 - timedelta(hours=2), launch_at=launch, creator="Dev") == []
