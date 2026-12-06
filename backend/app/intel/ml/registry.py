"""File-based model registry for Alpha ML V3: one JSON per model plus an index, in a directory the caller names
(the research volume on the VPS, or a folder on the owner's computer). No database table, no production write.

Statuses, and the only transitions this code makes:
  rejected            evaluated, did not beat the frozen V2 prior at matched coverage
  offline_candidate   beat the prior on development folds; may be written up for the owner
There is deliberately no `promote`: shadow scoring, paper or live use needs a new, owner-approved design
(ML_READINESS.md, OPERATIONAL_READINESS.md). `promote()` exists only to fail loudly.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.intel.ml import ML_VERSION

STATUSES = ("rejected", "offline_candidate")


class PromotionRefused(RuntimeError):
    pass


class Registry:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        (self.root / "models").mkdir(parents=True, exist_ok=True)
        self.index_path = self.root / "index.json"

    def _index(self) -> list[dict[str, Any]]:
        if not self.index_path.exists():
            return []
        return json.loads(self.index_path.read_text(encoding="utf-8"))

    def register(self, record: dict[str, Any]) -> dict[str, Any]:
        if record.get("status") not in STATUSES:
            raise ValueError(f"status must be one of {STATUSES}")
        if not record.get("readiness", {}).get("status") == "READY_FOR_OFFLINE_EXPERIMENT":
            raise PromotionRefused("a model trained on data that was not READY_FOR_OFFLINE_EXPERIMENT is not registered")
        body = {**record, "ml_version": ML_VERSION, "registered_at": datetime.now(timezone.utc).isoformat()}
        mid = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:12]
        body["id"] = mid
        (self.root / "models" / f"{mid}.json").write_text(json.dumps(body, indent=2, default=str), encoding="utf-8")
        idx = self._index()
        idx.append({k: body.get(k) for k in ("id", "status", "kind", "dataset_hash", "registered_at", "label",
                                              "horizon", "summary")})
        self.index_path.write_text(json.dumps(idx, indent=2, default=str), encoding="utf-8")
        return body

    def list(self) -> list[dict[str, Any]]:
        return self._index()

    def get(self, mid: str) -> dict[str, Any]:
        if not mid.isalnum():
            raise ValueError("bad model id")
        return json.loads((self.root / "models" / f"{mid}.json").read_text(encoding="utf-8"))

    def promote(self, mid: str, to: str) -> None:
        raise PromotionRefused(
            "promotion is not implemented: any use beyond an offline candidate needs a new owner-approved design")
