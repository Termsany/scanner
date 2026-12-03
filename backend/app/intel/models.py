"""Intelligence V2 tables. Additive only: new `intel_*` tables, no change to any existing table.

`init_db()` creates them like every other table (create_all + additive columns), so a deploy needs no manual step.
All times are UTC (`DateTime(timezone=True)`). Prices and USD amounts use `Dec` (exact Decimal: NUMERIC on
PostgreSQL, decimal text on SQLite); raw on-chain amounts use `RawUnits` (integer base units as NUMERIC(78,0),
which holds any uint256).

Time columns (see docs/intelligence/DATA_DICTIONARY.md):
  event_time      when the fact was true in the market, as far as the provider says (None when it does not say)
  observed_at     when Sirb read it (the scanner cycle's clock)
  provider_time   the provider's own timestamp for the value, when it gives one
  ingested_at     when the row was written
  available_at    the earliest moment a strategy could have used it: max(observed_at, every input's fetch time)
A backtest may only use a row at time t if available_at <= t (tests/test_intel_lookahead.py).
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from app.models import Base, utcnow

# BigInteger primary keys on PostgreSQL; SQLite only auto-increments INTEGER PRIMARY KEY.
BigId = BigInteger().with_variant(Integer(), "sqlite")


class Dec(TypeDecorator):
    """Exact decimal. NUMERIC(precision, scale) on PostgreSQL; text on SQLite (its NUMERIC is a float)."""

    impl = Numeric
    cache_ok = True

    def __init__(self, precision: int = 38, scale: int = 18) -> None:
        super().__init__(precision=precision, scale=scale, asdecimal=True)
        self.precision = precision
        self.scale = scale

    def load_dialect_impl(self, dialect):
        if dialect.name == "sqlite":
            return dialect.type_descriptor(String(self.precision + 3))
        return dialect.type_descriptor(Numeric(self.precision, self.scale, asdecimal=True))

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        d = value if isinstance(value, Decimal) else Decimal(str(value))
        if not d.is_finite():
            raise ValueError(f"non-finite decimal {value!r}")
        if self.scale == 0 and d != d.to_integral_value():
            raise ValueError(f"base units must be whole numbers: {value!r}")
        return format(d, "f") if dialect.name == "sqlite" else d

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value if isinstance(value, Decimal) else Decimal(str(value))


def Price() -> Dec:  # noqa: N802 - reads like a type
    """Tiny per-token prices (pump.fun ~1e-8 SOL): 40 decimal places keep a full 28-digit Decimal on PostgreSQL
    (the default NUMERIC(38, 18) would keep only ~10 significant digits)."""
    return Dec(60, 40)


def RawUnits() -> Dec:  # noqa: N802 - reads like a type
    """Integer base units (lamports, raw SPL units, wei). 78 digits hold any uint256."""
    return Dec(78, 0)


# ---- lifecycle -------------------------------------------------------------------------------------------------
class State:
    DISCOVERED = "DISCOVERED"
    EVALUATED = "EVALUATED"
    REJECTED = "REJECTED"
    SIGNALLED = "SIGNALLED"
    TRACKING = "TRACKING"
    COMPLETED = "COMPLETED"
    EXPIRED = "EXPIRED"
    DATA_UNAVAILABLE = "DATA_UNAVAILABLE"

    ALL = (DISCOVERED, EVALUATED, REJECTED, SIGNALLED, TRACKING, COMPLETED, EXPIRED, DATA_UNAVAILABLE)
    TERMINAL = (COMPLETED, EXPIRED, DATA_UNAVAILABLE)


# ---- 1. candidate observations ---------------------------------------------------------------------------------
class CandidateObservation(Base):
    """One row per candidate per scanner cycle: what the scanner saw and what it decided, rejected ones included."""

    __tablename__ = "intel_candidate_observations"
    __table_args__ = (
        UniqueConstraint("observation_key", name="uq_intel_obs_key"),
        Index("ix_intel_obs_token_time", "chain", "token_address", "observed_at"),
        Index("ix_intel_obs_time", "observed_at"),
        Index("ix_intel_obs_stage", "stage", "observed_at"),
    )

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    observation_key: Mapped[str] = mapped_column(String(64))     # sha256(chain|address|cycle_id)
    cycle_id: Mapped[str] = mapped_column(String(40))             # the scanner cycle's start time (ISO, UTC)
    chain: Mapped[str] = mapped_column(String(16))
    token_address: Mapped[str] = mapped_column(String(64))
    symbol: Mapped[str] = mapped_column(String(64), default="")
    # DISCOVERED (no market data came back) | REJECTED (filters, cycle cap, score) | EVALUATED (scored)
    stage: Mapped[str] = mapped_column(String(20))
    reject_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    discovery_sources: Mapped[list[Any]] = mapped_column(JSON, default=list)
    score_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    score_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    signalled: Mapped[bool] = mapped_column(Boolean, default=False)
    legacy_signal_id: Mapped[int | None] = mapped_column(Integer, nullable=True)   # signals.id when V1 signalled
    feature_snapshot_id: Mapped[int | None] = mapped_column(
        ForeignKey("intel_feature_snapshots.id", ondelete="SET NULL"), nullable=True)
    provider: Mapped[str] = mapped_column(String(32), default="dexscreener")
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---- 2. feature snapshots --------------------------------------------------------------------------------------
class FeatureSnapshot(Base):
    """Point-in-time features of one candidate, with per-field provenance and explicit missing / stale lists."""

    __tablename__ = "intel_feature_snapshots"
    __table_args__ = (
        UniqueConstraint("snapshot_key", name="uq_intel_fs_key"),
        Index("ix_intel_fs_token_avail", "chain", "token_address", "available_at"),
        Index("ix_intel_fs_avail", "available_at"),
    )

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    snapshot_key: Mapped[str] = mapped_column(String(64))         # sha256(chain|address|observed_at|schema)
    chain: Mapped[str] = mapped_column(String(16))
    token_address: Mapped[str] = mapped_column(String(64))
    feature_schema_version: Mapped[str] = mapped_column(String(16))
    score_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    score_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    score_badge: Mapped[str | None] = mapped_column(String(16), nullable=True)
    score_hard_fail: Mapped[str | None] = mapped_column(String(40), nullable=True)
    score_components: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)  # key -> points
    features: Mapped[dict[str, Any]] = mapped_column(JSON)          # name -> value (None = unknown)
    provenance: Mapped[dict[str, Any]] = mapped_column(JSON)        # compact: features.compact_provenance
    missing_fields: Mapped[list[Any]] = mapped_column(JSON, default=list)
    stale_fields: Mapped[list[Any]] = mapped_column(JSON, default=list)
    n_missing: Mapped[int] = mapped_column(Integer, default=0)
    content_hash: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(24), default="live")   # live | legacy_import
    event_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---- 3. signal events ------------------------------------------------------------------------------------------
class SignalEvent(Base):
    """A decision that gets its outcome measured: a V1 signal, a research-band candidate or a shadow score.

    mode: production_v1 (mirrors a real `signals` row) | research (V1 score below the signal threshold, tracked to
    measure the score bands and false negatives) | shadow (an experimental score; never acted on).
    """

    __tablename__ = "intel_signal_events"
    __table_args__ = (
        UniqueConstraint("event_key", name="uq_intel_se_key"),
        Index("ix_intel_se_state", "state"),
        Index("ix_intel_se_token_time", "chain", "token_address", "signal_time"),
        Index("ix_intel_se_strategy_time", "strategy_id", "signal_time"),
    )

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    event_key: Mapped[str] = mapped_column(String(64))            # sha256(strategy|version|chain|address|time)
    strategy_id: Mapped[str] = mapped_column(String(48))           # v1_baseline | v1_research | shadow:<name>
    strategy_version: Mapped[str] = mapped_column(String(16))
    mode: Mapped[str] = mapped_column(String(16))                   # production_v1 | research | shadow
    decision: Mapped[str] = mapped_column(String(12))               # signalled | rejected
    state: Mapped[str] = mapped_column(String(20))
    state_history: Mapped[list[Any]] = mapped_column(JSON, default=list)   # [{state, at, reason}]
    chain: Mapped[str] = mapped_column(String(16))
    token_address: Mapped[str] = mapped_column(String(64))
    symbol: Mapped[str] = mapped_column(String(64), default="")
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    sample_weight: Mapped[float] = mapped_column(Float, default=1.0)   # 1 / sampling rate (negatives are sampled)
    signal_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    entry_price_usd: Mapped[Decimal | None] = mapped_column(Dec(), nullable=True)
    entry_liquidity_usd: Mapped[Decimal | None] = mapped_column(Dec(28, 8), nullable=True)
    feature_snapshot_id: Mapped[int | None] = mapped_column(
        ForeignKey("intel_feature_snapshots.id", ondelete="SET NULL"), nullable=True)
    legacy_signal_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    track_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_priced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


# ---- 4. signal outcomes ----------------------------------------------------------------------------------------
class IntelSignalOutcome(Base):
    """Outcome of one event at one horizon. `status` is never COMPLETE without data behind it."""

    __tablename__ = "intel_signal_outcomes"
    __table_args__ = (
        UniqueConstraint("signal_event_id", "horizon", name="uq_intel_so_event_horizon"),
        Index("ix_intel_so_status", "status"),
    )

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    signal_event_id: Mapped[int] = mapped_column(ForeignKey("intel_signal_events.id", ondelete="CASCADE"))
    horizon: Mapped[str] = mapped_column(String(4))                 # 1m 5m 15m 30m 1h 6h 24h 72h 7d
    horizon_seconds: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))                 # COMPLETE | DATA_UNAVAILABLE | EXPIRED
    outcome_version: Mapped[str] = mapped_column(String(16))
    price_usd: Mapped[Decimal | None] = mapped_column(Dec(), nullable=True)
    gross_return_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_return_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    mfe_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    mae_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_drawdown_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    time_to_peak_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    liquidity_change_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    sellable: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    rug: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    first_hit: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)       # "t20_s10" -> target|stop|...
    time_to_target_s: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    time_to_stop_s: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    n_points: Mapped[int] = mapped_column(Integer, default=0)
    max_gap_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source: Mapped[str | None] = mapped_column(String(24), nullable=True)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---- price path for outcomes -----------------------------------------------------------------------------------
class PriceObservation(Base):
    """A price (and liquidity) seen for a tracked token. OHLC filled when the source is a candle."""

    __tablename__ = "intel_price_observations"
    __table_args__ = (
        UniqueConstraint("chain", "token_address", "ts", "source", name="uq_intel_px"),
        Index("ix_intel_px_token_ts", "chain", "token_address", "ts"),
    )

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    chain: Mapped[str] = mapped_column(String(16))
    token_address: Mapped[str] = mapped_column(String(64))
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))         # observation time / candle start
    interval_s: Mapped[int] = mapped_column(Integer, default=0)            # 0 = point; >0 = candle length
    price_usd: Mapped[Decimal | None] = mapped_column(Dec(), nullable=True)   # point price / candle close
    high_usd: Mapped[Decimal | None] = mapped_column(Dec(), nullable=True)
    low_usd: Mapped[Decimal | None] = mapped_column(Dec(), nullable=True)
    liquidity_usd: Mapped[Decimal | None] = mapped_column(Dec(28, 8), nullable=True)
    present: Mapped[bool] = mapped_column(Boolean, default=True)   # False: the provider no longer lists the pair
    source: Mapped[str] = mapped_column(String(24))                 # dexscreener | gecko_15m | legacy_snapshot
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---- 5. wallet performance snapshots ---------------------------------------------------------------------------
class WalletPerformanceSnapshot(Base):
    __tablename__ = "intel_wallet_perf_snapshots"
    __table_args__ = (
        UniqueConstraint("chain", "wallet", "window_days", "bucket", name="uq_intel_wps"),
        Index("ix_intel_wps_wallet_time", "wallet", "observed_at"),
    )

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    chain: Mapped[str] = mapped_column(String(16))
    wallet: Mapped[str] = mapped_column(String(64))
    window_days: Mapped[int] = mapped_column(Integer)
    bucket: Mapped[str] = mapped_column(String(16))               # the UTC day the snapshot stands for
    trades: Mapped[int] = mapped_column(Integer, default=0)
    closed_trades: Mapped[int] = mapped_column(Integer, default=0)
    wins: Mapped[int] = mapped_column(Integer, default=0)
    realized_pnl_usd: Mapped[Decimal | None] = mapped_column(Dec(28, 8), nullable=True)
    stats: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    source: Mapped[str] = mapped_column(String(24), default="wallet_trades")
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---- 6. market regime snapshots --------------------------------------------------------------------------------
class MarketRegimeSnapshot(Base):
    __tablename__ = "intel_market_regime_snapshots"
    __table_args__ = (UniqueConstraint("chain", "bucket_start", "method_version", name="uq_intel_regime"),)

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    chain: Mapped[str] = mapped_column(String(16))
    bucket_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))   # hour bucket, UTC
    method_version: Mapped[str] = mapped_column(String(16))
    regime: Mapped[str] = mapped_column(String(16))                 # risk_on | neutral | risk_off | unknown
    n_candidates: Mapped[int] = mapped_column(Integer, default=0)
    median_change_h1: Mapped[float | None] = mapped_column(Float, nullable=True)
    share_up_h1: Mapped[float | None] = mapped_column(Float, nullable=True)
    total_volume_h1: Mapped[Decimal | None] = mapped_column(Dec(28, 2), nullable=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---- 7. strategy versions --------------------------------------------------------------------------------------
class StrategyVersion(Base):
    __tablename__ = "intel_strategy_versions"
    __table_args__ = (UniqueConstraint("strategy_id", "version", name="uq_intel_strategy_version"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_id: Mapped[str] = mapped_column(String(48))
    version: Mapped[str] = mapped_column(String(16))
    kind: Mapped[str] = mapped_column(String(16))                   # baseline | research | shadow
    config: Mapped[dict[str, Any]] = mapped_column(JSON)
    config_hash: Mapped[str] = mapped_column(String(64))
    description: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---- 8./9. backtests -------------------------------------------------------------------------------------------
class BacktestRun(Base):
    __tablename__ = "intel_backtest_runs"
    __table_args__ = (
        UniqueConstraint("run_id", name="uq_intel_bt_run"),
        Index("ix_intel_bt_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(12), default="queued")  # queued | running | done | failed
    strategy_id: Mapped[str] = mapped_column(String(48))
    strategy_version: Mapped[str] = mapped_column(String(16))
    feature_schema_version: Mapped[str] = mapped_column(String(16))
    dataset_version: Mapped[str | None] = mapped_column(String(64), nullable=True)   # hash of the input events
    config: Mapped[dict[str, Any]] = mapped_column(JSON)
    config_hash: Mapped[str] = mapped_column(String(64))
    seed: Mapped[int] = mapped_column(Integer)
    git_commit: Mapped[str | None] = mapped_column(String(48), nullable=True)
    assumptions: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    split: Mapped[str | None] = mapped_column(String(16), nullable=True)   # train | validation | test | all
    period_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    n_events: Mapped[int | None] = mapped_column(Integer, nullable=True)
    n_trades: Mapped[int | None] = mapped_column(Integer, nullable=True)
    metrics: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_s: Mapped[float | None] = mapped_column(Float, nullable=True)


class BacktestTrade(Base):
    __tablename__ = "intel_backtest_trades"
    __table_args__ = (
        UniqueConstraint("run_pk", "seq", name="uq_intel_btt_seq"),
        Index("ix_intel_btt_run", "run_pk"),
    )

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    run_pk: Mapped[int] = mapped_column(ForeignKey("intel_backtest_runs.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(Integer)
    signal_event_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    chain: Mapped[str] = mapped_column(String(16))
    token_address: Mapped[str] = mapped_column(String(64))
    signal_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    entry_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    exit_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    entry_price: Mapped[Decimal | None] = mapped_column(Dec(), nullable=True)
    exit_price: Mapped[Decimal | None] = mapped_column(Dec(), nullable=True)
    size_usd: Mapped[Decimal] = mapped_column(Dec(28, 8))
    filled_frac: Mapped[float] = mapped_column(Float, default=1.0)
    gross_pnl_usd: Mapped[Decimal | None] = mapped_column(Dec(28, 8), nullable=True)
    net_pnl_usd: Mapped[Decimal | None] = mapped_column(Dec(28, 8), nullable=True)
    costs: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    exit_reason: Mapped[str] = mapped_column(String(24))
    status: Mapped[str] = mapped_column(String(16))                  # filled | failed | skipped


# ---- 10. data quality events + job checkpoints -----------------------------------------------------------------
class DataQualityEvent(Base):
    """missing_field | stale_field | duplicate | out_of_order | provider_error | rate_limited | capture_dropped |
    coverage_gap | lookahead_blocked | dead_token"""

    __tablename__ = "intel_data_quality_events"
    __table_args__ = (Index("ix_intel_dq_kind_time", "kind", "observed_at"),)

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(24))
    provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    chain: Mapped[str | None] = mapped_column(String(16), nullable=True)
    token_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    count: Mapped[int] = mapped_column(Integer, default=1)
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class JobCheckpoint(Base):
    """Resumable jobs (backfill) and worker heartbeats: one row per job name."""

    __tablename__ = "intel_job_checkpoints"

    job: Mapped[str] = mapped_column(String(64), primary_key=True)
    cursor: Mapped[str | None] = mapped_column(String(200), nullable=True)
    state: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    requests_used: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="idle")  # idle | running | done | failed
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)     # store.acquire_lease
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


# Smart Money Intelligence V2 tables (intel_sm_*), Phase 3 and 4.
from app.intel.sm import models as _sm_models  # noqa: E402,F401
from app.intel.early import models as _ed_models  # noqa: E402,F401  (register intel_ed_* tables)
from app.intel.alpha import models as _av2_models  # noqa: E402,F401  (register intel_av2_* tables)
