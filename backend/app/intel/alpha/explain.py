"""Signal explainability (Phase 8, §18). Version xp-1.0.0.

Every Alpha V2 evaluation carries a structured explanation built only from stored evidence: why the token was
discovered, why the opportunity looks attractive (or not), which smart wallets contributed (never Sirb's own),
how many independent entities took part, the market phase, freshness, execution feasibility, risk indicators,
missing data, and why the gates accepted, watched or rejected it. Reason codes are deterministic strings, so the
same evidence always gives the same codes.

`summary` is a fixed template over those fields. An LLM may later turn the structure into prose, but it receives
only this structure, cannot add facts, and has no way to change a gate or authorise a trade.
"""

from __future__ import annotations

from typing import Any

from app.intel.alpha import EXPLAIN_VERSION


def _top(components: dict[str, Any], n: int = 3, low: bool = False) -> list[tuple[str, float]]:
    xs = [(k, float(v)) for k, v in (components or {}).items() if v is not None]
    xs.sort(key=lambda kv: kv[1], reverse=not low)
    return xs[:n]


def reason_codes(*, opp: dict[str, Any], entry: dict[str, Any], phase: dict[str, Any], fresh: dict[str, Any],
                 ex: dict[str, Any], risk: dict[str, Any], conf: dict[str, Any], gates: dict[str, Any],
                 regime: str | None) -> list[str]:
    codes = [f"DECISION_{gates['decision']}", f"PHASE_{phase['phase']}", f"FRESH_{fresh.get('state')}",
             f"ENTRY_{entry.get('class')}", f"EXEC_{ex.get('status')}", f"REGIME_{regime or 'UNKNOWN'}"]
    for k, v in _top(opp.get("components") or {}, 2):
        if v >= 60:
            codes.append(f"OPP_STRONG_{k.upper()}")
    for k, v in _top(opp.get("components") or {}, 2, low=True):
        if v < 35:
            codes.append(f"OPP_WEAK_{k.upper()}")
    for k, v in (risk.get("dimensions") or {}).items():
        if v is not None and v >= 50:
            codes.append(f"RISK_{k.upper()}")
    if not risk.get("security_known"):
        codes.append("SEC_UNKNOWN")
    for h in risk.get("hard_failures") or []:
        codes.append(f"SEC_HARD_{h.upper().split(':')[0]}")
    if conf.get("value", 0) < 0.5:
        codes.append("CONF_LOW")
    codes += [c for c in gates.get("reasons", []) if c not in codes]
    seen, out = set(), []
    for c in codes:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def explanation(*, ctx: Any, f: dict[str, Any], opp: dict[str, Any], sm: dict[str, Any], entry: dict[str, Any],
                phase: dict[str, Any], fresh: dict[str, Any], ex: dict[str, Any], risk: dict[str, Any],
                conf: dict[str, Any], gates: dict[str, Any], regime: dict[str, Any], indicators: list[dict[str, Any]],
                own_wallets: set[str]) -> dict[str, Any]:
    acc = ((ctx.sm or {}).get("accumulation") or {})
    wallets = [w for w in (acc.get("qualified_buyer_wallets") or []) if w not in own_wallets][:10]
    disc: list[str] = []
    if ctx.discovery_sources:
        disc.append("scanner sources: " + ", ".join(sorted(ctx.discovery_sources)[:6]))
    if ctx.early is not None:
        disc.append(f"early discovery (lifecycle {f.get('lifecycle')})")
    if f.get("sm_qualified_buyers"):
        disc.append(f"{f['sm_qualified_buyers']} qualified smart wallets bought")
    attractive = [f"{k} {v:.0f}" for k, v in _top(opp.get("components") or {}, 3) if v >= 50]
    weak = [f"{k} {v:.0f}" for k, v in _top(opp.get("components") or {}, 3, low=True) if v < 50]
    missing = sorted(set(list((f.get("missing") or {}).keys())[:12] + list(phase.get("missing") or [])[:6] +
                         list(ex.get("missing") or []) + list(risk.get("unknown") or [])))
    out = {
        "discovered_because": disc or ["not recorded"],
        "attractive_because": attractive, "weak_points": weak,
        "smart_wallets": wallets, "smart_wallets_total": f.get("sm_qualified_buyers"),
        "independent_entities": f.get("sm_independent_buyers"),
        "first_buyer_entities": (((ctx.early or {}).get("first_buyers") or {}).get("independent") or {}).get("entities"),
        "market_phase": {"phase": phase["phase"], "confidence": phase.get("confidence"),
                         "evidence": phase.get("evidence"), "changed_from": phase.get("previous")
                         if phase.get("changed") else None},
        "freshness": {"state": fresh.get("state"), "evidence_age_s": fresh.get("evidence_age_s"),
                      "reasons": fresh.get("reasons")},
        "execution": {"status": ex.get("status"), "basis": ex.get("basis"), "estimated": True, "confirmed": False,
                      "price_impact_pct": ex.get("price_impact_pct"), "round_trip_cost_pct": ex.get("round_trip_cost_pct"),
                      "break_even_move_pct": ex.get("break_even_move_pct"), "reasons": ex.get("reasons")},
        "risk_indicators": [{"kind": i.get("kind"), "status": i.get("status"), "severity": i.get("severity"),
                             "confidence": i.get("confidence")} for i in indicators],
        "risk_unknown": risk.get("unknown"), "security_known": risk.get("security_known"),
        "missing_data": missing,
        "decision": gates["decision"],
        "decision_reasons": gates.get("reasons"),
        "regime": regime.get("regime"),
        "version": EXPLAIN_VERSION,
    }
    out["summary"] = summary(out, opp, entry, risk, conf)
    return out


def summary(x: dict[str, Any], opp: dict[str, Any], entry: dict[str, Any], risk: dict[str, Any],
            conf: dict[str, Any]) -> str:
    def n(v: Any) -> str:
        return "unknown" if v is None else f"{v:.0f}" if isinstance(v, (int, float)) else str(v)
    parts = [f"{x['decision']}.",
             f"Opportunity {n(opp.get('score'))}, entry timing {n(entry.get('score'))} ({entry.get('class')}),",
             f"risk {n(risk.get('score'))}, data confidence {conf.get('value', 0):.2f}.",
             f"Phase {x['market_phase']['phase']}, freshness {x['freshness']['state']},",
             f"execution {x['execution']['status']} (estimated, {x['execution']['basis'] or 'no basis'})."]
    if x["smart_wallets_total"]:
        parts.append(f"{x['smart_wallets_total']} qualified wallets, {n(x['independent_entities'])} independent.")
    if x["risk_indicators"]:
        parts.append("Risk indicators: " + ", ".join(sorted({i['kind'] for i in x['risk_indicators']})) + ".")
    if not x["security_known"]:
        parts.append("Security unknown (not treated as safe).")
    if x["decision_reasons"]:
        parts.append("Reasons: " + ", ".join(x["decision_reasons"][:5]) + ".")
    return " ".join(parts)
