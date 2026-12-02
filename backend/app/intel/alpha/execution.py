"""Execution feasibility (Phase 8, §9). Experimental (ex-1.0.0-exp). Estimates only: nothing is signed, sent or
simulated on chain, and an estimate is never reported as a confirmed execution.

Bases, best first:
* `quote`            a read-only aggregator quote (Jupiter lite, keyless, INTEL_QUOTES_ENABLED, shared research
                     budget), used only while younger than quote_max_age_s;
* `curve_reserves`   pump.fun bonding curve: price impact from the exact constant-product reserves the curve-state
                     stream reported (virtual SOL = curve_virtual_sol + real SOL reserve);
* `reported_liquidity`  a pool's liquidity as DexScreener reports it, treated as a constant-product pool with half
                     the liquidity on the quote side. A chart number, so the result is marked lower-confidence.
Chart prices are never used as executable prices: they only scale USD amounts.

Costs (per side unless noted): swap fee (assumed per venue), network + priority fee (assumed), token taxes
(from the security report; unknown on EVM chains is reported as unknown, never as zero), price impact, and the
slippage expected from the entry delay (volatility x sqrt(delay)). Break-even move = the gain needed to recover
the round trip: cost / (1 - cost).
"""

from __future__ import annotations

import math
from typing import Any

from app.intel.alpha import EXECUTION_VERSION


def _r(x: float | None, n: int = 3) -> float | None:
    return None if x is None else round(x, n)


def impact_cp(size_quote: float, reserve_quote: float) -> float | None:
    """Buy price impact (%) on a constant-product pool: average price / spot - 1 = size / reserve."""
    if reserve_quote is None or reserve_quote <= 0:
        return None
    return size_quote / reserve_quote * 100


def feasibility(f: dict[str, Any], cfg: dict[str, Any], *, chain: str, curve: dict[str, Any] | None,
                quote: dict[str, Any] | None, security: dict[str, Any], sol_usd: float | None,
                as_of_ts: float) -> dict[str, Any]:
    xc = cfg["execution"]
    reasons: list[str] = []
    missing: list[str] = []
    is_sol = chain == "solana"
    size_sol = float(xc["position_sol"]) if is_sol else None
    size_usd = (size_sol * sol_usd if size_sol is not None and sol_usd else None) if is_sol \
        else float(xc["position_usd"])
    liq = f.get("liquidity_usd")
    on_curve = bool(curve) or f.get("curve_status") in ("bonding_curve", "curve")
    basis, impact, venue = None, None, None
    q_age = None
    if quote and quote.get("at") is not None:
        q_age = as_of_ts - float(quote["at"])
    if quote and q_age is not None and q_age <= float(xc["quote_max_age_s"]) and quote.get("price_impact_pct") is not None:
        basis, impact = "quote", float(quote["price_impact_pct"])
        venue = "solana_curve" if on_curve else ("solana_amm" if is_sol else "evm_amm")
    elif curve and curve.get("real_sol_lamports") is not None and is_sol:
        vsol = float(xc["curve_virtual_sol"]) + float(curve["real_sol_lamports"]) / 1e9
        basis, impact, venue = "curve_reserves", impact_cp(size_sol or 0.0, vsol), "solana_curve"
    elif liq:
        reserve_usd = float(liq) / 2
        if size_usd is None:
            missing.append("SOL/USD price for sizing")
        else:
            basis, impact = "reported_liquidity", impact_cp(size_usd, reserve_usd)
            venue = "solana_amm" if is_sol else "evm_amm"
    else:
        missing.append("liquidity / reserves / quote")
    if quote and q_age is not None and q_age > float(xc["quote_max_age_s"]):
        reasons.append(f"quote {q_age:.0f}s old (ignored)")

    fee_pct = float(xc["fees_pct"].get(venue or "", 0.3)) if venue else None
    net_fee_pct = None
    nf = xc["network_fee"]
    if is_sol and size_sol:
        net_fee_pct = (float(nf["solana_sol"]) + float(nf["solana_priority_sol"])) / size_sol * 100
    elif not is_sol and size_usd:
        net_fee_pct = float(nf.get(f"{chain}_usd", 1.0)) / size_usd * 100
    bt, st = security.get("buy_tax"), security.get("sell_tax")
    taxes_known = bt is not None and st is not None
    tax_pct = (float(bt or 0) + float(st or 0)) if taxes_known else (0.0 if is_sol else None)
    if not taxes_known and not is_sol:
        missing.append("token taxes")
    if is_sol and not taxes_known:
        reasons.append("taxes assumed 0 (SPL tokens without transfer fees); unverified")
    delay = float(xc["entry_delay_s"].get(chain, 3.0))
    vol = f.get("vol_15m_pct")
    delay_slip = None if vol is None else vol * math.sqrt(delay / 900)
    if delay_slip is None:
        missing.append("volatility for entry-delay slippage")

    exit_blocked = []
    for k, why in (("is_honeypot", "honeypot"), ("cannot_sell_all", "cannot sell all"),
                   ("transfer_pausable", "transfers can be paused")):
        if security.get(k) is True:
            exit_blocked.append(why)
    if st is not None and float(st) >= 50:
        exit_blocked.append(f"sell tax {st}%")
    sec_known = security.get("known", False)

    rt = None
    if impact is not None and fee_pct is not None and net_fee_pct is not None and tax_pct is not None:
        rt = 2 * impact + 2 * fee_pct + 2 * net_fee_pct + tax_pct + (delay_slip or 0.0)
    breakeven = None if rt is None or rt >= 100 else rt / (100 - rt) * 100
    deteriorating = (f.get("liq_change_15m_pct") is not None and f["liq_change_15m_pct"] <= -20)

    if exit_blocked:
        status = "INFEASIBLE"
        reasons += [f"exit blocked: {x}" for x in exit_blocked]
    elif basis is None:
        status = "UNKNOWN"
    elif liq is not None and float(liq) < float(xc["min_liquidity_usd"]) and basis != "curve_reserves":
        status = "INFEASIBLE"
        reasons.append(f"liquidity ${float(liq):,.0f} below ${float(xc['min_liquidity_usd']):,.0f}")
    elif impact is not None and impact > float(xc["max_impact_pct"]):
        status = "INFEASIBLE"
        reasons.append(f"price impact {impact:.2f}% above {xc['max_impact_pct']}%")
    elif rt is None:
        status = "UNKNOWN"
    elif rt > float(xc["max_round_trip_pct"]):
        status = "INFEASIBLE"
        reasons.append(f"round trip {rt:.1f}% above {xc['max_round_trip_pct']}%")
    elif rt > float(xc["marginal_round_trip_pct"]) or deteriorating:
        status = "MARGINAL"
        reasons.append(f"round trip {rt:.1f}%" + ("; liquidity falling" if deteriorating else ""))
    else:
        status = "FEASIBLE"
    conf = {"quote": 0.9, "curve_reserves": 0.85, "reported_liquidity": 0.5}.get(basis or "", 0.0)
    if not sec_known:
        conf *= 0.6
        reasons.append("security status unknown")
    if missing:
        conf *= 0.7
    score = None
    if status == "INFEASIBLE":
        score = 0.0
    elif rt is not None:
        score = max(0.0, min(100.0, 100 - rt * 6)) * (0.8 if status == "MARGINAL" else 1.0)
    return {"status": status, "estimated": True, "confirmed": False, "basis": basis, "venue": venue,
            "position_sol": size_sol, "position_usd": _r(size_usd, 2), "price_impact_pct": _r(impact),
            "fee_pct_per_side": fee_pct, "network_fee_pct_per_side": _r(net_fee_pct, 4),
            "tax_pct_round_trip": _r(tax_pct), "taxes_known": taxes_known, "entry_delay_s": delay,
            "delay_slippage_pct": _r(delay_slip), "round_trip_cost_pct": _r(rt), "break_even_move_pct": _r(breakeven),
            "exit_feasible": not exit_blocked if sec_known or exit_blocked else None,
            "market_deteriorating": deteriorating, "quote_age_s": _r(q_age, 1), "confidence": _r(conf),
            "score": _r(score, 1), "missing": missing, "reasons": reasons, "version": EXECUTION_VERSION,
            "assumptions": {"fees_pct": xc["fees_pct"], "network_fee": xc["network_fee"],
                            "curve_virtual_sol": xc["curve_virtual_sol"]}}
