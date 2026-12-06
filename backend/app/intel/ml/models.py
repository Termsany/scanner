"""CPU-only models for Alpha ML V3, pure Python (no numpy): a few thousand rows and ~20 features train in well
under a second on one core, on the VPS or on a laptop.

* `Encoder`: fitted on training rows only. Numeric -> standardised with a missing indicator (mean-imputed);
  booleans -> 0/1 with a missing indicator; categoricals -> one-hot over the levels seen in training (unseen ->
  all zeros). The encoder is stored with the model so scoring never refits on test data.
* `LogisticModel`: L2-regularised logistic regression fitted by Newton-IRLS, sample weights honoured
  (population sampling weights). Deterministic.
* `PriorBaseline`: the frozen Alpha V2 prior, `opportunity_score` as the ranking. Every model is compared with it
  at matched coverage; a model that does not beat it is not a candidate.
"""

from __future__ import annotations

import math
from typing import Any

from app.intel.ml.dataset import BOOLEAN, CATEGORICAL, NUMERIC

Example = dict[str, Any]


def _num(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None if v is None else float(v)
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


class Encoder:
    def __init__(self) -> None:
        self.mean: dict[str, float] = {}
        self.std: dict[str, float] = {}
        self.levels: dict[str, list[str]] = {}
        self.names: list[str] = []

    def fit(self, rows: list[Example]) -> "Encoder":
        for k in NUMERIC + BOOLEAN:
            vals = [v for v in (_num(r["x"].get(k)) for r in rows) if v is not None]
            m = sum(vals) / len(vals) if vals else 0.0
            sd = math.sqrt(sum((v - m) ** 2 for v in vals) / len(vals)) if len(vals) > 1 else 0.0
            self.mean[k], self.std[k] = m, (sd if sd > 1e-12 else 1.0)
        for k in CATEGORICAL:
            self.levels[k] = sorted({str(r["x"].get(k)) for r in rows if r["x"].get(k) is not None})
        self.names = ([f"{k}" for k in NUMERIC + BOOLEAN] + [f"{k}__missing" for k in NUMERIC + BOOLEAN]
                      + [f"{k}={lv}" for k in CATEGORICAL for lv in self.levels[k]])
        return self

    def transform(self, row: Example) -> list[float]:
        vals, miss = [], []
        for k in NUMERIC + BOOLEAN:
            v = _num(row["x"].get(k))
            miss.append(1.0 if v is None else 0.0)
            vals.append(0.0 if v is None else (v - self.mean[k]) / self.std[k])
        cats = []
        for k in CATEGORICAL:
            v = row["x"].get(k)
            cats += [1.0 if v is not None and str(v) == lv else 0.0 for lv in self.levels[k]]
        return vals + miss + cats

    def to_dict(self) -> dict[str, Any]:
        return {"mean": self.mean, "std": self.std, "levels": self.levels, "names": self.names}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Encoder":
        e = cls()
        e.mean, e.std, e.levels, e.names = d["mean"], d["std"], d["levels"], d["names"]
        return e


def _sigmoid(z: float) -> float:
    if z >= 0:
        return 1.0 / (1.0 + math.exp(-z))
    ez = math.exp(z)
    return ez / (1.0 + ez)


class LogisticModel:
    """L2 logistic regression fitted by Newton-IRLS (bias not penalised). Converges in a handful of steps, so a
    fit on a few thousand rows is about a second of one CPU core in pure Python."""
    kind = "logistic_l2"

    def __init__(self, l2: float = 1.0, iters: int = 25, tol: float = 1e-6) -> None:
        self.l2, self.iters, self.tol = l2, iters, tol
        self.enc = Encoder()
        self.w: list[float] = []
        self.b = 0.0
        self.steps = 0

    def fit(self, rows: list[Example]) -> "LogisticModel":
        if not rows:
            raise ValueError("no training rows")
        self.enc.fit(rows)
        X = [[1.0] + self.enc.transform(r) for r in rows]           # column 0 is the bias
        y = [float(r["y"]) for r in rows]
        sw = [float(r.get("weight") or 1.0) for r in rows]
        d = len(X[0])
        beta = [0.0] * d
        p0 = sum(w * t for w, t in zip(sw, y)) / sum(sw)
        if 0 < p0 < 1:
            beta[0] = math.log(p0 / (1 - p0))
        for step in range(self.iters):
            g = [self.l2 * beta[j] if j else 0.0 for j in range(d)]
            H = [[(self.l2 if (i == j and i) else 0.0) for j in range(d)] for i in range(d)]
            for xi, yi, wi in zip(X, y, sw):
                p = _sigmoid(sum(a * c for a, c in zip(beta, xi)))
                e, h = (p - yi) * wi, max(p * (1 - p), 1e-9) * wi
                nz = [(j, xj) for j, xj in enumerate(xi) if xj]
                for j, xj in nz:
                    g[j] += e * xj
                    row = H[j]
                    for k, xk in nz:
                        if k >= j:
                            row[k] += h * xj * xk
            for j in range(d):
                for k in range(j):
                    H[j][k] = H[k][j]
                H[j][j] += 1e-9
            delta = _solve(H, g)
            beta = [b - s for b, s in zip(beta, delta)]
            self.steps = step + 1
            if max(abs(s) for s in delta) < self.tol:
                break
        self.b, self.w = beta[0], beta[1:]
        return self

    def predict(self, rows: list[Example]) -> list[float]:
        return [_sigmoid(self.b + sum(a * c for a, c in zip(self.w, self.enc.transform(r)))) for r in rows]

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "l2": self.l2, "iters": self.iters, "newton_steps": self.steps, "bias": self.b,
                "weights": dict(zip(self.enc.names, self.w)), "encoder": self.enc.to_dict()}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "LogisticModel":
        m = cls(d["l2"], d["iters"])
        m.enc = Encoder.from_dict(d["encoder"])
        m.b = d["bias"]
        m.w = [d["weights"][n] for n in m.enc.names]
        return m


def _solve(A: list[list[float]], b: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting (A is small: features + 1)."""
    n = len(b)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(M[r][c]))
        M[c], M[p] = M[p], M[c]
        piv = M[c][c]
        if abs(piv) < 1e-15:
            continue
        for r in range(c + 1, n):
            f = M[r][c] / piv
            if f:
                for k in range(c, n + 1):
                    M[r][k] -= f * M[c][k]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        piv = M[r][r]
        x[r] = 0.0 if abs(piv) < 1e-15 else (M[r][n] - sum(M[r][k] * x[k] for k in range(r + 1, n))) / piv
    return x


class PriorBaseline:
    """The frozen V2 prior: rank by opportunity_score (a heuristic rank, not a probability)."""
    kind = "v2_prior"

    def fit(self, rows: list[Example]) -> "PriorBaseline":
        return self

    def predict(self, rows: list[Example]) -> list[float]:
        return [(_num(r["x"].get("opportunity_score")) or 0.0) / 100.0 for r in rows]

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "score": "opportunity_score"}


class V1Baseline(PriorBaseline):
    """The production V1 score as a ranking, for the V1 / V2 / V3 comparison."""
    kind = "v1_score"

    def predict(self, rows: list[Example]) -> list[float]:
        return [(_num(r["x"].get("v1_score")) or 0.0) / 100.0 for r in rows]

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "score": "v1_score"}
