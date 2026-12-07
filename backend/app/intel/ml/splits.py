"""Chronological splits for Alpha ML V3 (VALIDATION_PROTOCOL.md §3, ROADMAP Phase 10).

* Final test: the last 20 % of time, by token. A token belongs to the split of its FIRST example, so no token
  is in both. `development()` never returns final-test rows. Opening the final split is a separate, explicit
  call (`final_test`) that the trainer makes once, only on the owner's approval (`--open-final`).
* Walk-forward folds inside development: expanding training window, then a test window. Training rows are
  purged when their label would not be known before the test window starts (label_available_at > test start),
  and an embargo gap after each training window keeps rows whose features overlap the test window's market
  out of training. Tokens that appear in a test window are removed from that fold's training set.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

Example = dict[str, Any]


def _t(s: str) -> datetime:
    t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _g(e: Example) -> str:
    """The unit kept whole across splits: the deployer group when known, else the token."""
    return e.get("group") or e["key"]


def _first_seen(examples: list[Example]) -> dict[str, datetime]:
    first: dict[str, datetime] = {}
    for e in examples:
        t = _t(e["as_of"])
        if _g(e) not in first or t < first[_g(e)]:
            first[_g(e)] = t
    return first


def split_final(examples: list[Example], dev_share: float = 0.8) -> tuple[list[Example], list[Example], datetime | None]:
    """(development, final_test, cut). Cut on group first-seen time so a token (or deployer group) is never on both sides."""
    first = _first_seen(examples)
    if not first:
        return [], [], None
    order = sorted(first.values())
    k = int(len(order) * dev_share)
    if k >= len(order):
        return list(examples), [], None
    cut = order[k]
    dev = [e for e in examples if first[_g(e)] < cut]
    test = [e for e in examples if first[_g(e)] >= cut]
    return dev, test, cut


def development(examples: list[Example], dev_share: float = 0.8) -> list[Example]:
    return split_final(examples, dev_share)[0]


def final_test(examples: list[Example], dev_share: float = 0.8) -> list[Example]:
    return split_final(examples, dev_share)[1]


def walk_forward(examples: list[Example], *, folds: int = 4, min_train_share: float = 0.4,
                 embargo: timedelta = timedelta(hours=6)) -> list[dict[str, Any]]:
    """Expanding-window folds over `examples` (already the development split).

    The time range after the first `min_train_share` is cut into `folds` equal test windows. For window k:
      test   = examples with as_of in [start_k, end_k)
      train  = examples with label_available_at <= start_k - embargo   (purge + embargo)
               and whose token does not appear in the test window.
    """
    if not examples:
        return []
    ex = sorted(examples, key=lambda e: e["as_of"])
    t0, t1 = _t(ex[0]["as_of"]), _t(ex[-1]["as_of"])
    span = t1 - t0
    if span.total_seconds() <= 0:
        return []
    start = t0 + span * min_train_share
    width = (t1 - start) / folds
    out = []
    for k in range(folds):
        a = start + width * k
        b = start + width * (k + 1) if k < folds - 1 else t1 + timedelta(microseconds=1)
        test = [e for e in ex if a <= _t(e["as_of"]) < b]
        test_keys = {_g(e) for e in test}
        limit = a - embargo
        train = [e for e in ex if _t(e["label_available_at"]) <= limit and _g(e) not in test_keys]
        purged = sum(1 for e in ex if _t(e["as_of"]) < a and _t(e["label_available_at"]) > limit)
        out.append({"fold": k, "test_start": a.isoformat(), "test_end": b.isoformat(), "train": train,
                    "test": test, "purged": purged, "embargo_hours": embargo.total_seconds() / 3600})
    return out


def assert_no_overlap(fold: dict[str, Any]) -> None:
    """Fold invariants, used by the trainer before every fit and by the tests."""
    start = _t(fold["test_start"])
    emb = timedelta(hours=fold["embargo_hours"])
    test_keys = {_g(e) for e in fold["test"]}
    for e in fold["train"]:
        if _t(e["label_available_at"]) > start - emb:
            raise AssertionError("a training label is not known before the test window (purge failed)")
        if _g(e) in test_keys:
            raise AssertionError("a token (or its deployer group) is in both train and test")


def purge_before(examples: list[Example], cut: datetime, embargo: timedelta) -> list[Example]:
    """Rows whose label was known by `cut - embargo`: what a model fitted at the final cut could have used."""
    return [e for e in examples if _t(e["label_available_at"]) <= cut - embargo]
