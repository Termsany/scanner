"""Sirb Alpha Intelligence V2: historical data, outcomes, backtests and research. Research only.

Isolation rule (tested in tests/test_intel_isolation.py): nothing under app.intel is imported by the live trader,
the paper engine, the ETH trader or the V1 scorer, and nothing here creates a `signals` row, publishes to the
live signal channel or calls an executor. Every writer is behind an INTEL_* flag that defaults to off.
"""

FEATURE_SCHEMA_VERSION = "fs-1.0.0"   # bump when a feature is added, removed or its meaning changes
OUTCOME_VERSION = "oc-1.0.0"          # bump when outcome maths changes
