"""One Alpha V2 evaluation of one candidate at one moment (pure; reproducible from the stored Ctx and config).

The same inputs and the same config hash always give the same output: no clock, no randomness, no I/O.
"""

from __future__ import annotations

from typing import Any

from app.intel.alpha import VERSIONS
from app.intel.alpha import config as C
from app.intel.alpha import execution as X
from app.intel.alpha import explain as E
from app.intel.alpha import features as F
from app.intel.alpha import gates as G
from app.intel.alpha import phase as P
from app.intel.alpha import scores as S
from app.intel.alpha import timing as T


def evaluate(ctx: F.Ctx, config: dict[str, Any], *, own_wallets: set[str] | None = None,
             ctx_counts: dict[str, Any] | None = None) -> dict[str, Any]:
    f = F.build(ctx)
    regime = ctx.regime or {"regime": "UNKNOWN"}
    cfg, applied = C.effective(config["body"], chain=ctx.chain, age_s=f.get("age_s"),
                               liquidity_usd=f.get("liquidity_usd"), regime=regime.get("regime"))
    kinds = {i.get("kind") for i in ctx.indicators if i.get("kind")}
    sec = S.security_view(ctx.snapshot, ctx.chain)
    ext = T.extension(f, cfg, chain=ctx.chain, regime=regime.get("regime"))
    prior_phase = (ctx.prior or {}).get("phase")
    ph = P.classify(f, extension_score=ext.get("score"), indicator_kinds=kinds,
                    too_late=float(cfg["entry"]["too_late_extension"]), previous=prior_phase)
    ex = X.feasibility(f, cfg, chain=ctx.chain, curve=ctx.curve, quote=ctx.quote, security=sec, sol_usd=ctx.sol_usd,
                       as_of_ts=ctx.as_of.timestamp())
    rk = S.risk(f, cfg, sec=sec, early=ctx.early, indicators=ctx.indicators, ex=ex)
    fr = T.freshness(f, cfg, as_of=ctx.as_of, prior=ctx.prior, phase=ph["phase"], risk=rk.get("score"),
                     exec_status=ex.get("status"))
    dc = S.data_confidence(f, cfg, sec=sec, ex=ex, ctx_counts=ctx_counts or {})
    en = T.entry_score(f, cfg, phase=ph, ext=ext, fresh=fr, execution=ex, data_confidence=dc["value"])
    det = T.detectors(f, phase=ph["phase"], prior_phase=prior_phase, ext=ext.get("score"), indicator_kinds=kinds)
    op = S.opportunity(f, cfg, fresh=fr, indicator_kinds=kinds)
    smd = S.smart_money(f, ctx.sm)
    le = S.liquidity_execution(f, ex)
    kw = dict(cfg=cfg, f=f, opp=op, risk=rk, conf=dc, ex=ex, entry=en, indicators=ctx.indicators)
    gt = G.evaluate(**kw)
    abl = G.ablations(**kw)
    codes = E.reason_codes(opp=op, entry=en, phase=ph, fresh=fr, ex=ex, risk=rk, conf=dc, gates=gt,
                           regime=regime.get("regime"))
    xp = E.explanation(ctx=ctx, f=f, opp=op, sm=smd, entry=en, phase=ph, fresh=fr, ex=ex, risk=rk, conf=dc,
                       gates=gt, regime=regime, indicators=ctx.indicators, own_wallets=own_wallets or set())
    return {
        "chain": ctx.chain, "token": ctx.token, "as_of": ctx.as_of, "config_id": config["id"],
        "config_hash": config["hash"], "config_overrides": applied, "versions": VERSIONS, "features": f,
        "phase": ph, "extension": ext, "freshness": fr, "detectors": det, "execution": ex,
        "opportunity": op, "smart_money": smd, "entry": en, "liquidity_execution": le, "risk": rk,
        "confidence": dc, "regime": regime, "gates": gt, "ablations": abl, "reason_codes": codes,
        "explanation": xp, "decision": gt["decision"], "live_execution": False,
    }
