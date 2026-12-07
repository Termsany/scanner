"""Alpha ML V3 (Phase 10): offline machine-learning research over Alpha V2 evaluations. EXPERIMENTAL.

What this package is:
  * a point-in-time dataset builder (features known at `as_of`, labels known only after `as_of + horizon`);
  * leakage checks that refuse a dataset instead of warning about it;
  * walk-forward folds with purge and embargo, tokens kept whole, on the development split only;
  * small CPU-only models in pure Python (standardised L2 logistic regression; the frozen V2 prior as baseline);
  * a file-based model registry whose highest status is `offline_candidate`.

What it is not, and cannot become without a new owner-approved design:
  * nothing here is imported by the live trader, the paper engine, the ETH trader or the V1 scorer
    (tests/test_intel_isolation.py and tests/test_ml_v3.py check it);
  * nothing here writes a `signals` row, an order, a position or any production table;
  * training refuses to run while `ml_readiness` says NOT_READY (ML_READINESS.md), and no registry status
    enables trading use. Promotion beyond `offline_candidate` is not implemented on purpose.

Everything is standard library only, so the same code trains inside the research container or on the owner's
Windows computer from an exported dataset file (docs/intelligence/ML_V3.md).
"""

ML_VERSION = "ml-v3-0.1.0-exp"
DATASET_VERSION = "ds-1.0.0"    # bump when a feature, the label rule or the row filter changes
