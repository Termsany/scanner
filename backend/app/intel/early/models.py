"""Early Discovery and Anti-Manipulation tables (Phase 5 and 6). Additive only: new `intel_ed_*` tables.

Time columns, everywhere:
  event_time      when it happened (chain block time, or the provider's own time; NULL when nobody says)
  time_source     where event_time came from: chain | provider | receipt (our receive time, an approximation)
  detected_at     when Sirb's process received it
  ingested_at     when the research ingestor stored it
  available_at    when research may use it (>= detected_at); point-in-time reads filter on this
Raw on-chain amounts are integer base units (RawUnits); prices are exact Decimals (Dec).
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, BigInteger, DateTime, Float, Index, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.intel.models import BigId, Dec, Price, RawUnits  # noqa: F401 (Price re-exported)
from app.models import Base, utcnow




class EdEvent(Base):
    """One normalized discovery event (TOKEN_CREATED, POOL_CREATED, FIRST_TRADE, SWAP, LIQUIDITY_ADDED,
    LIQUIDITY_REMOVED, BONDING_CURVE_PROGRESS, TOKEN_GRADUATED, WALLET_ENTRY, WALLET_EXIT)."""

    __tablename__ = "intel_ed_events"
    __table_args__ = (UniqueConstraint("event_key", name="uq_intel_ed_ev_key"),
                      Index("ix_intel_ed_ev_token_time", "chain", "token_address", "detected_at"),
                      Index("ix_intel_ed_ev_kind_time", "kind", "detected_at"),
                      Index("ix_intel_ed_ev_avail", "available_at"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    event_key: Mapped[str] = mapped_column(String(64))
    chain: Mapped[str] = mapped_column(String(16))
    kind: Mapped[str] = mapped_column(String(24))
    token_address: Mapped[str] = mapped_column(String(64))
    pool_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tx: Mapped[str | None] = mapped_column(String(100), nullable=True)
    slot: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    wallet: Mapped[str | None] = mapped_column(String(64), nullable=True)
    event_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    time_source: Mapped[str] = mapped_column(String(12))
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    provider: Mapped[str] = mapped_column(String(32))
    commitment: Mapped[str] = mapped_column(String(12))       # processed | confirmed | finalized | provider
    confidence: Mapped[float] = mapped_column(Float)
    data: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


class EdTick(Base):
    """A high-resolution price point: an observed swap (with wallet when known) or a pool/curve state after a slot.
    An observed price is what a trade paid or the state's marginal price, never an executable quote."""

    __tablename__ = "intel_ed_ticks"
    __table_args__ = (UniqueConstraint("tick_key", name="uq_intel_ed_tick_key"),
                      Index("ix_intel_ed_tick_token_ts", "chain", "token_address", "ts"),
                      Index("ix_intel_ed_tick_ts", "ts"),
                      Index("ix_intel_ed_tick_token_avail", "chain", "token_address", "available_at"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    tick_key: Mapped[str] = mapped_column(String(64))
    chain: Mapped[str] = mapped_column(String(16))
    token_address: Mapped[str] = mapped_column(String(64))
    pool_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    kind: Mapped[str] = mapped_column(String(12))              # swap | curve_state
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    time_source: Mapped[str] = mapped_column(String(12))
    slot: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    tx: Mapped[str | None] = mapped_column(String(100), nullable=True)
    side: Mapped[int] = mapped_column(Integer, default=0)      # +1 buy, -1 sell, 0 state
    wallet: Mapped[str | None] = mapped_column(String(64), nullable=True)
    token_raw: Mapped[Decimal | None] = mapped_column(RawUnits(), nullable=True)
    token_decimals: Mapped[int] = mapped_column(Integer, default=6)
    quote_raw: Mapped[Decimal | None] = mapped_column(RawUnits(), nullable=True)   # lamports
    price_native: Mapped[Decimal | None] = mapped_column(Price(), nullable=True)     # SOL per whole token
    price_usd: Mapped[Decimal | None] = mapped_column(Price(), nullable=True)
    usd_source: Mapped[str | None] = mapped_column(String(24), nullable=True)     # sol_series | None (missing)
    liquidity_native_raw: Mapped[Decimal | None] = mapped_column(RawUnits(), nullable=True)
    provider: Mapped[str] = mapped_column(String(32))
    flags: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    # Timestamp integrity (Phase 9). `ts` stays the tick's best event time (receipt time for pumpportal, which
    # carries no block time). Each source of time is kept apart; NULL means unknown, never "same as ts".
    chain_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)    # block time
    provider_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # provider's own
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)    # scanner receipt
    ingested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)    # research worker
    persisted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True,
                                                          server_default=func.now())                # database
    # when research may use it: >= received_at and >= ingested_at; a backfilled tick is available only from its
    # ingestion, whatever its event time. Rows written before Phase 9 have NULL: unknown, excluded from
    # point-in-time features (app.intel.alpha.load) instead of assumed.
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class EdTickBar(Base):
    """Downsampled ticks (one-minute bars) kept after the raw ticks expire."""

    __tablename__ = "intel_ed_tick_bars"
    __table_args__ = (UniqueConstraint("chain", "token_address", "minute", "provider", name="uq_intel_ed_bar"),
                      Index("ix_intel_ed_bar_token", "chain", "token_address", "minute"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    chain: Mapped[str] = mapped_column(String(16))
    token_address: Mapped[str] = mapped_column(String(64))
    minute: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    provider: Mapped[str] = mapped_column(String(32))
    open_native: Mapped[Decimal | None] = mapped_column(Price(), nullable=True)
    high_native: Mapped[Decimal | None] = mapped_column(Price(), nullable=True)
    low_native: Mapped[Decimal | None] = mapped_column(Price(), nullable=True)
    close_native: Mapped[Decimal | None] = mapped_column(Price(), nullable=True)
    n_ticks: Mapped[int] = mapped_column(Integer, default=0)
    n_swaps: Mapped[int] = mapped_column(Integer, default=0)
    buy_quote_raw: Mapped[Decimal | None] = mapped_column(RawUnits(), nullable=True)
    sell_quote_raw: Mapped[Decimal | None] = mapped_column(RawUnits(), nullable=True)
    unique_wallets: Mapped[int] = mapped_column(Integer, default=0)


class EdStreamGap(Base):
    """A window in which a stream was down (or the tap dropped items): coverage is incomplete there."""

    __tablename__ = "intel_ed_stream_gaps"
    __table_args__ = (UniqueConstraint("source", "started_at", name="uq_intel_ed_gap"),)

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(32))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str] = mapped_column(String(32))      # disconnected | tap_overflow | ingest_lag
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


class EdLaunch(Base):
    """One token launch, with its outcome added later and stamped with when the outcome became known."""

    __tablename__ = "intel_ed_launches"
    __table_args__ = (UniqueConstraint("chain", "token_address", name="uq_intel_ed_launch"),
                      Index("ix_intel_ed_launch_dep", "chain", "deployer", "created_at"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    chain: Mapped[str] = mapped_column(String(16))
    token_address: Mapped[str] = mapped_column(String(64))
    deployer: Mapped[str | None] = mapped_column(String(64), nullable=True)
    funder: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_time_source: Mapped[str] = mapped_column(String(12))
    platform: Mapped[str] = mapped_column(String(24))              # pump_fun | dex_pool
    dev_initial_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    graduated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    max_progress: Mapped[float | None] = mapped_column(Float, nullable=True)
    dev_sold_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    liquidity_removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    outcome: Mapped[str | None] = mapped_column(String(24), nullable=True)   # graduated | died | rugged | open
    outcome_known_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    evidence: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


class EdLifecycleEvent(Base):
    """Append-only token lifecycle transitions (version `tl-*`)."""

    __tablename__ = "intel_ed_lifecycle_events"
    __table_args__ = (UniqueConstraint("event_key", name="uq_intel_ed_lc_key"),
                      Index("ix_intel_ed_lc_token", "chain", "token_address", "effective_at"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    event_key: Mapped[str] = mapped_column(String(64))
    chain: Mapped[str] = mapped_column(String(16))
    token_address: Mapped[str] = mapped_column(String(64))
    from_state: Mapped[str | None] = mapped_column(String(24), nullable=True)
    to_state: Mapped[str] = mapped_column(String(24))
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    evidence_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    confidence: Mapped[str] = mapped_column(String(8))
    evidence: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    version: Mapped[str] = mapped_column(String(24))


class EdTokenScore(Base):
    """Shadow evaluation of a token as of a time: momentum features, first buyers, Early Discovery Score,
    manipulation risk, deployer reputation and the research decision (signal / rejected, with reasons)."""

    __tablename__ = "intel_ed_token_scores"
    __table_args__ = (UniqueConstraint("score_key", name="uq_intel_ed_ts_key"),
                      Index("ix_intel_ed_ts_token", "chain", "token_address", "as_of"),
                      Index("ix_intel_ed_ts_asof", "as_of"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    score_key: Mapped[str] = mapped_column(String(64))
    chain: Mapped[str] = mapped_column(String(16))
    token_address: Mapped[str] = mapped_column(String(64))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    first_detected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[str] = mapped_column(String(24))
    lifecycle: Mapped[str | None] = mapped_column(String(24), nullable=True)
    early_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    early_components: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    features: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    first_buyers: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    risk_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    risk_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    risk: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    deployer: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    sm_v2_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    decision: Mapped[str] = mapped_column(String(12))           # signal | rejected | watch
    reasons: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    signal_event_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class EdManipulation(Base):
    """One manipulation indicator with its evidence. status: observed (seen directly in the data) or inferred
    (a heuristic suspicion). Never a verdict of fraud."""

    __tablename__ = "intel_ed_manipulation"
    __table_args__ = (UniqueConstraint("indicator_key", name="uq_intel_ed_mi_key"),
                      Index("ix_intel_ed_mi_token", "chain", "token_address", "observed_at"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    indicator_key: Mapped[str] = mapped_column(String(64))
    chain: Mapped[str] = mapped_column(String(16))
    token_address: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(10))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    severity: Mapped[str] = mapped_column(String(8))            # low | medium | high
    confidence: Mapped[float] = mapped_column(Float)
    coverage: Mapped[float] = mapped_column(Float)              # share of the window the data covered
    explanation: Mapped[str] = mapped_column(String(300))
    evidence: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    version: Mapped[str] = mapped_column(String(24))


class EdDeployerSnapshot(Base):
    """Point-in-time deployer reputation (only launches whose outcome was known by as_of)."""

    __tablename__ = "intel_ed_deployer_snapshots"
    __table_args__ = (UniqueConstraint("chain", "deployer", "bucket", "version", name="uq_intel_ed_dep"),
                      Index("ix_intel_ed_dep_time", "chain", "deployer", "as_of"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    chain: Mapped[str] = mapped_column(String(16))
    deployer: Mapped[str] = mapped_column(String(64))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    bucket: Mapped[str] = mapped_column(String(20))
    version: Mapped[str] = mapped_column(String(24))
    n_launches: Mapped[int] = mapped_column(Integer)
    n_known_outcomes: Mapped[int] = mapped_column(Integer)
    reputation: Mapped[float | None] = mapped_column(Float, nullable=True)
    risk: Mapped[float | None] = mapped_column(Float, nullable=True)
    confidence: Mapped[float] = mapped_column(Float)
    evidence: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
