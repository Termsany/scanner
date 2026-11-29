"""Read-only: every closed paper trade of the last 7 days with the features known at entry, as JSON lines."""
import asyncio, json
from datetime import timedelta
from sqlalchemy import select
from app.db import SessionLocal
from app.models import PaperPosition, WalletTrade, Signal, Token
from app.live import _now
from app.repository import utc
BAD = ("restart", "feed_lost")
async def main():
    since = _now() - timedelta(days=7)
    async with SessionLocal() as s:
        rows = (await s.execute(select(PaperPosition).where(PaperPosition.entry_time >= since, PaperPosition.status == "closed"))).scalars().all()
        rows = [p for p in rows if p.exit_reason not in BAD and p.pnl_pct is not None]
        wt_ids = {p.leader_trade_id for p in rows if p.leader_trade_id}
        wts = {t.id: t for t in (await s.execute(select(WalletTrade).where(WalletTrade.id.in_(wt_ids)))).scalars()} if wt_ids else {}
        sig_tokens = {p.token_address for p in rows if (p.trigger or "").startswith("score")}
        toks = {t.address: t.id for t in (await s.execute(select(Token).where(Token.address.in_(sig_tokens)))).scalars()} if sig_tokens else {}
        sigs = {}
        if toks:
            for sg in (await s.execute(select(Signal).where(Signal.token_id.in_(set(toks.values())), Signal.created_at >= since - timedelta(hours=1)))).scalars():
                sigs.setdefault(sg.token_id, []).append(sg)
    for p in rows:
        et = utc(p.entry_time)
        d = {"s": p.strategy, "pnl": round(p.pnl_pct, 2), "usd": round(p.pnl_usd or 0, 2), "t": et.isoformat(),
             "hour": et.hour, "peak": p.peak_pct, "exit": p.exit_reason, "mint": p.token_address, "chain": str(p.chain.value)}
        f = {}
        if isinstance(p.features, dict):
            for k, v in p.features.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    f["c_" + k] = v
                elif isinstance(v, bool):
                    f["c_" + k] = int(v)
        t = wts.get(p.leader_trade_id) if p.leader_trade_id else None
        if t:
            f.update({"w_usd": t.usd_value, "w_liq": t.liquidity_usd, "w_mcap": t.market_cap, "w_score": t.alpha_score,
                      "w_first": int(bool(t.first_buy)), "w_pump": int(t.token_address.endswith("pump")),
                      "w_delay": (et - utc(t.block_time)).total_seconds() if t.block_time else None,
                      "w_entry_vs_leader": (p.entry_price / t.price_usd - 1) * 100 if t.price_usd else None})
        tid = toks.get(p.token_address)
        if tid and tid in sigs:
            cand = [sg for sg in sigs[tid] if utc(sg.created_at) <= et + timedelta(seconds=90)]
            if cand:
                sg = max(cand, key=lambda x: x.created_at)
                pl = sg.payload or {}
                f.update({"s_score": pl.get("score"), "s_liq": pl.get("liquidity_usd"), "s_vol_h1": pl.get("volume_h1"),
                          "s_chg_h1": pl.get("price_change_h1"), "s_mcap": pl.get("market_cap"),
                          "s_wallets": int(any("Tracked wallets" in r for r in pl.get("top_reasons") or [])),
                          "s_n_prior": sum(1 for x in sigs[tid] if x.id < sg.id)})
                if pl.get("liquidity_usd") and pl.get("volume_h1"):
                    f["s_vol_liq"] = pl["volume_h1"] / pl["liquidity_usd"]
        d["f"] = {k: v for k, v in f.items() if v is not None}
        print(json.dumps(d))
asyncio.run(main())
