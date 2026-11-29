"""Single-feature filters that hold up: for each strategy, try keep-above / keep-below cuts at feature quantiles;
a filter counts only when its kept trades beat the unfiltered strategy in BOTH halves of the period (time split),
keep at least MIN_KEEP_SHARE of the trades and MIN_N each half. Ranked by the worse half's average (robustness),
and the per-trade average is also shown without the 3 best trades (outlier check)."""
import json
import statistics as st
import sys
from collections import defaultdict

PATH = sys.argv[1] if len(sys.argv) > 1 else "feats.jsonl"
MIN_TRADES, MIN_N, MIN_KEEP_SHARE = 40, 12, 0.25
rows = [json.loads(l) for l in open(PATH, encoding="utf-8") if l.startswith("{")]
by = defaultdict(list)
for r in rows:
    by[r["s"]].append(r)


def avg(v):
    return st.mean(v) if v else float("nan")


def wo3(v):
    v = sorted(v)
    return st.mean(v[:-3]) if len(v) > 6 else float("nan")


report = []
for strat, g in sorted(by.items(), key=lambda kv: -len(kv[1])):
    if len(g) < MIN_TRADES:
        continue
    g.sort(key=lambda r: r["t"])
    mid = g[len(g) // 2]["t"]
    h1 = [r for r in g if r["t"] < mid]
    h2 = [r for r in g if r["t"] >= mid]
    base = (avg([r["pnl"] for r in h1]), avg([r["pnl"] for r in h2]))
    feats = sorted({k for r in g for k in r["f"]} | {"hour"})
    found = []
    for k in feats:
        get = (lambda r: r["hour"]) if k == "hour" else (lambda r, k=k: r["f"].get(k))
        vals = sorted(v for r in g if (v := get(r)) is not None)
        if len(vals) < MIN_TRADES or len(set(vals)) < 2:
            continue
        cuts = sorted({vals[int(len(vals) * q)] for q in (0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8)})
        for c in cuts:
            for side in (">=", "<"):
                keep = (lambda v: v >= c) if side == ">=" else (lambda v: v < c)
                k1 = [r["pnl"] for r in h1 if (v := get(r)) is not None and keep(v)]
                k2 = [r["pnl"] for r in h2 if (v := get(r)) is not None and keep(v)]
                if len(k1) < MIN_N or len(k2) < MIN_N or (len(k1) + len(k2)) < MIN_KEEP_SHARE * len(g):
                    continue
                a1, a2 = avg(k1), avg(k2)
                if a1 > base[0] and a2 > base[1]:
                    found.append((min(a1, a2), k, side, c, a1, a2, len(k1) + len(k2), wo3(k1 + k2)))
    found.sort(reverse=True)
    allp = [r["pnl"] for r in g]
    report.append((strat, len(g), avg(allp), base, wo3(allp), found[:4]))

for strat, n, a, base, w, found in report:
    print(f"\n{strat}: {n} trades, avg {a:+.1f}% (halves {base[0]:+.1f} / {base[1]:+.1f}), w/o top3 {w:+.1f}%")
    for mn, k, side, c, a1, a2, kn, kw in found:
        flip = " <- positive in both halves" if mn > 0 else ""
        print(f"   keep {k} {side} {c:.4g}: {kn} trades, halves {a1:+.1f} / {a2:+.1f}, w/o top3 {kw:+.1f}%{flip}")
    if not found:
        print("   no single filter beats it in both halves")
