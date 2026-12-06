"""Alpha ML V3 command line.

On the research host (needs the research database; read-only):
  python -m app.intel.ml export --out /data/ml/dataset-24h.jsonl [--horizon 24h --target 50 --stop 20]

Anywhere, including the owner's Windows computer (standard library only, no database):
  python -m app.intel.ml readiness --data dataset-24h.jsonl
  python -m app.intel.ml train --data dataset-24h.jsonl --registry ml-registry [--folds 4 --embargo-hours 6]
  python -m app.intel.ml list --registry ml-registry

`train` refuses while readiness is NOT_READY. `--open-final` scores the final 20 % once; use it only after the
owner approves the development write-up (VALIDATION_PROTOCOL.md §3).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _dump(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


async def _export(a: argparse.Namespace) -> dict:
    from sqlalchemy import func, select

    from app.api.research_alpha import _population
    from app.db import SessionLocal, engine
    from app.intel.early.models import EdTick
    from app.intel.ml.dataset import build, write_jsonl

    try:
        async with SessionLocal() as session:
            rows = await _population(session, limit=a.limit)
            unknown = (await session.execute(select(func.count()).select_from(EdTick)
                                             .where(EdTick.available_at.is_(None)))).scalar() or 0
    finally:
        await engine.dispose()
    examples, summary = build(rows, horizon=a.horizon, hit_key=f"t{a.target}_s{a.stop}")
    summary["ticks_unknown_availability"] = int(unknown)
    summary["population_rows"] = len(rows)
    write_jsonl(Path(a.out), examples, summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m app.intel.ml")
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export", help="research DB -> point-in-time dataset file (read-only)")
    e.add_argument("--out", required=True)
    e.add_argument("--horizon", default="24h")
    e.add_argument("--target", type=int, default=50)
    e.add_argument("--stop", type=int, default=20)
    e.add_argument("--limit", type=int, default=200_000)
    r = sub.add_parser("readiness")
    r.add_argument("--data", required=True)
    t = sub.add_parser("train")
    t.add_argument("--data", required=True)
    t.add_argument("--registry", required=True)
    t.add_argument("--folds", type=int, default=4)
    t.add_argument("--embargo-hours", type=float, default=6.0)
    t.add_argument("--open-final", action="store_true")
    ls = sub.add_parser("list")
    ls.add_argument("--registry", required=True)
    a = p.parse_args(argv)

    if a.cmd == "export":
        import asyncio

        _dump(asyncio.run(_export(a)))
        return 0
    if a.cmd == "list":
        from app.intel.ml.registry import Registry

        _dump(Registry(Path(a.registry)).list())
        return 0
    from app.intel.ml.dataset import read_jsonl
    from app.intel.ml.train import InsufficientData, readiness, train_offline

    examples, summary = read_jsonl(Path(a.data))
    horizon, hit_key = summary.get("horizon", "24h"), summary.get("hit_key", "t50_s20")
    if a.cmd == "readiness":
        _dump({"dataset": {k: summary.get(k) for k in ("examples", "tokens", "positive_tokens", "first", "last",
                                                        "hash")},
               **readiness(examples, summary, horizon=horizon, hit_key=hit_key)})
        return 0
    from app.intel.ml.registry import Registry

    try:
        rec = train_offline(examples, summary, horizon=horizon, hit_key=hit_key, folds=a.folds,
                            embargo_hours=a.embargo_hours, registry=Registry(Path(a.registry)),
                            open_final=a.open_final)
    except InsufficientData as exc:
        _dump({"trained": False, "reason": "NOT_READY", "blockers": exc.readiness["blockers"],
               "have": exc.readiness["have"], "requirements": exc.readiness["requirements"]})
        return 2
    _dump({"trained": True, "id": rec.get("id"), "status": rec["status"], "summary": rec["summary"],
           "folds_evaluated": rec["walk_forward"]["folds_evaluated"]})
    return 0


if __name__ == "__main__":
    sys.exit(main())
