"""Entry Timing Intelligence and Alpha Scoring V2 (Phase 8). Research only, shadow mode, off by default
(INTEL_ALPHA_V2_ENABLED). Runs in the research worker process. Nothing here can place, size or sign a trade:
decisions are research classifications stored in intel_av2_* tables and shadow intel_signal_events rows, which no
trading code reads. See docs/intelligence/ALPHA_SCORING_V2.md."""

FEATURE_VERSION = "av2f-1.1.0"   # 1.1: ticks filtered on available_at (Phase 9)
PHASE_VERSION = "mp-1.0.0-exp"
TIMING_VERSION = "et-1.0.0-exp"
EXECUTION_VERSION = "ex-1.1.0-exp"   # 1.1: quote round trip, exit route, quote lead (Phase 9)
OPPORTUNITY_VERSION = "op-1.0.0-exp"
RISK_VERSION = "rk-1.0.0-exp"
CONFIDENCE_VERSION = "dc-1.0.0"
REGIME_VERSION = "rg2-1.0.0-exp"
GATES_VERSION = "dg-1.0.0"
EXPLAIN_VERSION = "xp-1.0.0"
SIGNAL_STRATEGY = ("alpha_v2", "1.0.0")

VERSIONS = {"features": FEATURE_VERSION, "phase": PHASE_VERSION, "entry_timing": TIMING_VERSION,
            "execution": EXECUTION_VERSION, "opportunity": OPPORTUNITY_VERSION, "risk": RISK_VERSION,
            "confidence": CONFIDENCE_VERSION, "regime": REGIME_VERSION, "gates": GATES_VERSION,
            "explanation": EXPLAIN_VERSION}
