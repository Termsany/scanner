"""Research decision gates (Phase 8, §15). Version dg-1.0.0. Every gate is evaluated and recorded, in this order:

  1 security        confirmed security hard failures          -> REJECTED_SECURITY
  2 data            critical data availability                -> INSUFFICIENT_DATA
  3 manipulation    manipulation risk / blocked indicators     -> REJECTED_MANIPULATION
    liquidity       too little or collapsing liquidity         -> REJECTED_LIQUIDITY
  4 execution       execution feasibility                      -> REJECTED_EXECUTION
  5 entry timing    too late                                   -> REJECTED_LATE_ENTRY
                    wait for confirmation / pullback           -> WAIT_FOR_CONFIRMATION
  6 opportunity     opportunity quality                        -> WATCH, or REJECTED_LOW_OPPORTUNITY (an addition to
                                                                  the suggested list: weak opportunities are kept
                                                                  for research but are not "watch" material)
  7 confidence      statistical confidence and coverage        -> INSUFFICIENT_DATA / WATCH
  8 classification                                            -> SHADOW_ENTRY_CANDIDATE or WATCH

The decision is the outcome of the first gate that fails; all failures are kept as reasons. Unknown security can
never pass gate 8: such a candidate is at most WATCH. A high opportunity score cannot override gate 1. No gate can
trigger live trading: the output is a label stored in research tables.

`ablations` re-runs the same gates with one component switched off, so every baseline / ablation variant is
computed on the identical candidate at the identical moment (reproducible, no re-evaluation later).
"""

from __future__ import annotations

from typing import Any

from app.intel.alpha import GATES_VERSION

DECISIONS = ("REJECTED_SECURITY", "REJECTED_MANIPULATION", "REJECTED_LIQUIDITY", "REJECTED_EXECUTION",
             "REJECTED_LATE_ENTRY", "REJECTED_LOW_OPPORTUNITY", "INSUFFICIENT_DATA", "WATCH", "WAIT_FOR_CONFIRMATION",
             "SHADOW_ENTRY_CANDIDATE")
# Observed, high-severity indicators that block on their own (as in Phase 6's decide()).
BLOCK_OBSERVED_HIGH = {"deployer_funded_buyers", "bundled_launch", "sniper_concentration", "developer_accumulation",
                       "liquidity_deterioration", "rapid_liquidity_removal"}


def evaluate(*, cfg: dict[str, Any], f: dict[str, Any], opp: dict[str, Any], risk: dict[str, Any],
             conf: dict[str, Any], ex: dict[str, Any], entry: dict[str, Any], indicators: list[dict[str, Any]],
             skip: frozenset[str] = frozenset()) -> dict[str, Any]:
    g = cfg["gates"]
    rk = cfg["risk"]
    cc = cfg["confidence"]
    results: list[dict[str, Any]] = []

    def gate(name: str, passed: bool, decision: str | None, reasons: list[str]) -> None:
        results.append({"gate": name, "passed": passed, "decision": None if passed else decision,
                        "reasons": reasons, "skipped": name in skip})

    hard = risk.get("hard_failures") or []
    gate("security", not hard, "REJECTED_SECURITY", [f"SEC_{h.upper()}" for h in hard])
    miss = conf.get("missing_critical") or []
    data_missing = [m for m in miss if m in ("price", "liquidity")]
    bad = [x for x in (f.get("invalid") or []) if "after as_of" in x]       # future-stamped inputs
    gate("data", not data_missing and not bad, "INSUFFICIENT_DATA",
         [f"DATA_MISSING_{m.upper()}" for m in data_missing] +
         [f"DATA_INVALID_{x.split()[0].upper()}" for x in bad])
    blocked = [i for i in indicators if i.get("status") == "observed" and i.get("severity") == "high"
               and i.get("kind") in BLOCK_OBSERVED_HIGH]
    rs = risk.get("score")
    manip_r = [f"MANIP_{i['kind'].upper()}" for i in blocked]
    if rs is not None and rs > float(rk["max_risk"]):
        manip_r.append(f"RISK_SCORE_{rs:.0f}_ABOVE_{rk['max_risk']:.0f}")
    gate("manipulation", not manip_r or "manipulation" in skip, "REJECTED_MANIPULATION", manip_r)
    liq, lch = f.get("liquidity_usd"), f.get("liq_change_15m_pct")
    liq_r = []
    if liq is not None and liq < float(g["min_liquidity_usd"]) and ex.get("basis") != "curve_reserves":
        liq_r.append(f"LIQ_{liq:.0f}_BELOW_{g['min_liquidity_usd']:.0f}")
    if lch is not None and lch <= float(g["liquidity_drop_pct"]):
        liq_r.append(f"LIQ_DROP_{lch:.0f}PCT_15M")
    gate("liquidity", not liq_r or "liquidity" in skip, "REJECTED_LIQUIDITY", liq_r)
    ex_r = [f"EXEC_{r.upper().replace(' ', '_')[:40]}" for r in (ex.get("reasons") or [])] \
        if ex.get("status") == "INFEASIBLE" else []
    gate("execution", ex.get("status") != "INFEASIBLE" or "execution" in skip, "REJECTED_EXECUTION", ex_r)
    cls = entry.get("class")
    if "entry_timing" in skip:
        gate("entry_timing", True, None, [])
    elif cls in ("TOO_LATE",):
        gate("entry_timing", False, "REJECTED_LATE_ENTRY", [f"ENTRY_{cls}"] + entry.get("reasons", []))
    elif cls in ("WAIT_FOR_CONFIRMATION", "WAIT_FOR_PULLBACK"):
        gate("entry_timing", False, "WAIT_FOR_CONFIRMATION", [f"ENTRY_{cls}"])
    elif cls == "REJECT":
        gate("entry_timing", False, "REJECTED_LATE_ENTRY", ["ENTRY_REJECT"] + entry.get("reasons", []))
    else:
        gate("entry_timing", True, None, [f"ENTRY_{cls}"])
    os_ = opp.get("score")
    if os_ is None:
        gate("opportunity", False, "INSUFFICIENT_DATA", ["OPP_UNKNOWN"])
    elif os_ < float(g["opportunity_watch_min"]):
        gate("opportunity", False, "REJECTED_LOW_OPPORTUNITY", [f"OPP_{os_:.0f}_BELOW_{g['opportunity_watch_min']:.0f}"])
    elif os_ < float(g["opportunity_min"]):
        gate("opportunity", False, "WATCH", [f"OPP_{os_:.0f}_BELOW_{g['opportunity_min']:.0f}"])
    else:
        gate("opportunity", True, None, [f"OPP_{os_:.0f}"])
    cv = float(conf.get("value") or 0.0)
    conf_ok = cv >= float(cc["min"]) or "confidence" in skip
    gate("confidence", conf_ok, "INSUFFICIENT_DATA" if cv < float(cc["min"]) / 2 else "WATCH",
         [] if conf_ok else [f"CONF_{cv:.2f}_BELOW_{cc['min']}"] + [f"CONF_{x}" for x in conf.get("low_reasons", [])[:4]])
    sec_known = bool(risk.get("security_known"))
    final_ok = sec_known and (cls == "ENTER_CANDIDATE" or "entry_timing" in skip)
    gate("classification", final_ok, "WATCH",
         [] if final_ok else (["SEC_UNKNOWN_NOT_SAFE"] if not sec_known else [f"ENTRY_{cls}"]))
    failed = [r for r in results if not r["passed"]]
    decision = failed[0]["decision"] if failed else "SHADOW_ENTRY_CANDIDATE"
    reasons = [x for r in failed for x in r["reasons"]]
    return {"decision": decision, "gates": results, "reasons": reasons, "version": GATES_VERSION,
            "live_execution": False}


ABLATIONS = {"no_manipulation": frozenset({"manipulation"}), "no_entry_timing": frozenset({"entry_timing"}),
             "no_execution": frozenset({"execution"}), "no_liquidity": frozenset({"liquidity"}),
             "no_confidence": frozenset({"confidence"}),
             "opportunity_and_risk_only": frozenset({"entry_timing", "execution", "confidence"})}


def ablations(**kw: Any) -> dict[str, str]:
    """The decision each ablated variant would have made (security is never ablated)."""
    return {name: evaluate(**kw, skip=skip)["decision"] for name, skip in ABLATIONS.items()}
