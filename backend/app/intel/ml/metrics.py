"""Ranking and probability metrics, pure Python. All take (scores, labels, weights)."""

from __future__ import annotations

import math


def auc(scores: list[float], y: list[int]) -> float | None:
    """Rank AUC (ties count half). None when one class is absent."""
    pos = sum(1 for v in y if v == 1)
    neg = len(y) - pos
    if not pos or not neg:
        return None
    order = sorted(range(len(scores)), key=lambda i: scores[i])
    ranks = [0.0] * len(scores)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and scores[order[j + 1]] == scores[order[i]]:
            j += 1
        r = (i + j) / 2 + 1
        for k in range(i, j + 1):
            ranks[order[k]] = r
        i = j + 1
    s = sum(ranks[i] for i in range(len(y)) if y[i] == 1)
    return round((s - pos * (pos + 1) / 2) / (pos * neg), 4)


def brier(p: list[float], y: list[int]) -> float | None:
    return round(sum((a - b) ** 2 for a, b in zip(p, y)) / len(y), 4) if y else None


def log_loss(p: list[float], y: list[int]) -> float | None:
    if not y:
        return None
    eps = 1e-9
    return round(-sum(b * math.log(max(a, eps)) + (1 - b) * math.log(max(1 - a, eps)) for a, b in zip(p, y))
                 / len(y), 4)


def precision_at_k(scores: list[float], y: list[int], k: int, w: list[float] | None = None) -> float | None:
    """Hit rate of the top-k rows by score (matched coverage: every ranking is judged on the same k). With sampling
    weights (negatives are sampled at a rate, weight 1/rate), the rate is weighted so it estimates the population."""
    if k <= 0 or not y:
        return None
    top = sorted(range(len(scores)), key=lambda i: (-scores[i], i))[:k]
    w = w or [1.0] * len(y)
    tw = sum(w[i] for i in top)
    return round(sum(w[i] * y[i] for i in top) / tw, 4) if tw else None


def summary(scores: list[float], y: list[int], k: int) -> dict[str, float | int | None]:
    return {"n": len(y), "positives": sum(y), "auc": auc(scores, y), "precision_at_k": precision_at_k(scores, y, k),
            "k": k}
