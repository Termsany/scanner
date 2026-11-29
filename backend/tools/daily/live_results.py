import asyncio, statistics as st
from collections import defaultdict
from datetime import timedelta
from sqlalchemy import select
from app.db import SessionLocal
from app.models import LivePosition, WalletTrade
from app.live import _now
async def main():
    async with SessionLocal() as s:
        rows = (await s.execute(select(LivePosition).where(LivePosition.status == "closed", LivePosition.closed_at >= _now() - timedelta(days=7)))).scalars().all()
        ids = {p.leader_trade_id for p in rows if p.leader_trade_id}
        wts = {t.id: t for t in (await s.execute(select(WalletTrade).where(WalletTrade.id.in_(ids)))).scalars()} if ids else {}
    by = defaultdict(list)
    chase = defaultdict(list)
    for p in rows:
        k = (p.account, p.mode, (p.leader_wallet or "")[:6])
        by[k].append(p)
        t = wts.get(p.leader_trade_id)
        if t and t.price_usd and p.tokens_bought_raw and p.cost_usd and p.mode == "live":
            paid = (p.cost_usd / (int(p.tokens_bought_raw) / 1e6) / t.price_usd - 1) * 100
            chase["<5%" if paid < 5 else "5-20%" if paid < 20 else "20%+"].append(p.pnl_usd / p.cost_usd * 100)
    for k, g in sorted(by.items(), key=lambda kv: sum(p.pnl_usd or 0 for p in kv[1])):
        v = [p.pnl_usd or 0 for p in g]
        print(f"{k[0]:9s} {k[1]:4s} {k[2]:8s} n={len(g):3d} win {100*sum(x>0 for x in v)/len(v):3.0f}% total ${sum(v):+8.2f}")
    print("real copies by price paid vs leader:", {k: (len(v), round(st.mean(v), 1)) for k, v in chase.items()})
asyncio.run(main())
