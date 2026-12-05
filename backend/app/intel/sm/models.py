"""Smart Money Intelligence V2 tables (Phase 3 and 4). Additive only: new `intel_sm_*` tables.

Point-in-time rules (docs/intelligence/SMART_MONEY_V2.md):
  * the registry is an append-only event log (`intel_sm_registry_events`); the state of a wallet at time t is the
    last event with effective_at <= t. `intel_sm_wallets` is only a cache of the latest state.
  * every edge, metric snapshot, cluster snapshot and token score carries the time it became available; research
    at time t only reads rows available at or before t.
  * raw on-chain amounts are integer base units (RawUnits); USD values are exact Decimals (Dec).
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.intel.models import BigId, Dec, RawUnits
from app.models import Base, utcnow


class SmWallet(Base):
    """Latest known state per wallet (a cache; the history is in SmRegistryEvent)."""

    __tablename__ = "intel_sm_wallets"
    __table_args__ = (UniqueConstraint("chain", "address", name="uq_intel_sm_wallet"),
                      Index("ix_intel_sm_wallet_state", "state"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    chain: Mapped[str] = mapped_column(String(16))
    address: Mapped[str] = mapped_column(String(64))
    first_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    first_source: Mapped[str] = mapped_column(String(32))
    outcome_conditioned: Mapped[bool] = mapped_column(Boolean, default=False)  # found by looking at winners
    state: Mapped[str] = mapped_column(String(16), default="DISCOVERED")
    state_since: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    first_eligible_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    classification: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    score_version: Mapped[str | None] = mapped_column(String(24), nullable=True)
    last_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_evaluated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    synced_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class SmRegistryEvent(Base):
    """Append-only: every lifecycle change of a wallet, with the evidence known when it was decided."""

    __tablename__ = "intel_sm_registry_events"
    __table_args__ = (UniqueConstraint("event_key", name="uq_intel_sm_reg_key"),
                      Index("ix_intel_sm_reg_wallet_time", "chain", "address", "effective_at"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    event_key: Mapped[str] = mapped_column(String(64))       # sha256(chain|address|to_state|effective_at|version)
    chain: Mapped[str] = mapped_column(String(16))
    address: Mapped[str] = mapped_column(String(64))
    from_state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    to_state: Mapped[str] = mapped_column(String(16))
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))   # never earlier than the evidence
    evidence_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    criteria_version: Mapped[str] = mapped_column(String(24))
    score_version: Mapped[str | None] = mapped_column(String(24), nullable=True)
    source: Mapped[str] = mapped_column(String(32))          # discovery source or "evaluation" / "operator"
    reason: Mapped[str] = mapped_column(String(240), default="")
    evidence: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SmDiscovery(Base):
    """Why a wallet entered the universe: one row per (wallet, source, token). Includes tokens that later lost."""

    __tablename__ = "intel_sm_discoveries"
    __table_args__ = (UniqueConstraint("discovery_key", name="uq_intel_sm_disc_key"),
                      Index("ix_intel_sm_disc_wallet", "chain", "address"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    discovery_key: Mapped[str] = mapped_column(String(64))
    chain: Mapped[str] = mapped_column(String(16))
    address: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(32))          # holder_snapshot | early_buyer | tracked | v1_registry...
    token_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    outcome_conditioned: Mapped[bool] = mapped_column(Boolean, default=False)
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SmWalletTx(Base):
    """One wallet-side movement reconstructed from a transaction (a tx can give several)."""

    __tablename__ = "intel_sm_wallet_txs"
    __table_args__ = (UniqueConstraint("tx_key", name="uq_intel_sm_tx_key"),
                      Index("ix_intel_sm_tx_wallet_time", "chain", "wallet", "block_time"),
                      Index("ix_intel_sm_tx_token_time", "chain", "token_address", "block_time"),
                      Index("ix_intel_sm_tx_chain_time", "chain", "block_time"))     # graph window scan

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    tx_key: Mapped[str] = mapped_column(String(64))          # sha256(chain|tx_hash|wallet|token|leg)
    chain: Mapped[str] = mapped_column(String(16))
    wallet: Mapped[str] = mapped_column(String(64))
    tx_hash: Mapped[str] = mapped_column(String(128))
    leg: Mapped[int] = mapped_column(Integer, default=0)
    kind: Mapped[str] = mapped_column(String(16))   # buy sell transfer_in transfer_out airdrop native_in native_out failed
    token_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    raw_amount: Mapped[Decimal | None] = mapped_column(RawUnits(), nullable=True)
    decimals: Mapped[int | None] = mapped_column(Integer, nullable=True)
    quote_usd: Mapped[Decimal | None] = mapped_column(Dec(28, 8), nullable=True)    # value moved in quote, USD
    quote_native_raw: Mapped[Decimal | None] = mapped_column(RawUnits(), nullable=True)  # lamports, SOL-quoted
    fee_raw: Mapped[Decimal | None] = mapped_column(RawUnits(), nullable=True)      # native base units
    priority_fee_raw: Mapped[Decimal | None] = mapped_column(RawUnits(), nullable=True)
    fee_usd: Mapped[Decimal | None] = mapped_column(Dec(28, 8), nullable=True)
    counterparty: Mapped[str | None] = mapped_column(String(64), nullable=True)
    success: Mapped[bool] = mapped_column(Boolean, default=True)
    signed: Mapped[bool] = mapped_column(Boolean, default=True)
    flags: Mapped[list[Any]] = mapped_column(JSON, default=list)   # uncertainty: multi_token, token_to_token, ...
    block_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))       # when Sirb could know it
    source: Mapped[str] = mapped_column(String(24))          # solana_rpc | wallet_trades
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SmWalletMetrics(Base):
    """Point-in-time wallet metrics and the V2 quality score, as of `as_of` (only data available by then)."""

    __tablename__ = "intel_sm_wallet_metrics"
    __table_args__ = (UniqueConstraint("chain", "wallet", "bucket", "score_version", name="uq_intel_sm_wm"),
                      Index("ix_intel_sm_wm_wallet_time", "chain", "wallet", "as_of"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    chain: Mapped[str] = mapped_column(String(16))
    wallet: Mapped[str] = mapped_column(String(64))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    bucket: Mapped[str] = mapped_column(String(20))          # as_of rounded (hour), the idempotency key
    score_version: Mapped[str] = mapped_column(String(24))
    n_closed: Mapped[int] = mapped_column(Integer, default=0)
    metrics: Mapped[dict[str, Any]] = mapped_column(JSON)
    dimensions: Mapped[dict[str, Any]] = mapped_column(JSON)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    copyability: Mapped[float | None] = mapped_column(Float, nullable=True)
    classification: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SmEdge(Base):
    """A piece of relationship evidence between two wallets."""

    __tablename__ = "intel_sm_edges"
    __table_args__ = (UniqueConstraint("edge_key", name="uq_intel_sm_edge_key"),
                      Index("ix_intel_sm_edge_src", "chain", "src"), Index("ix_intel_sm_edge_dst", "chain", "dst"),
                      Index("ix_intel_sm_edge_avail", "chain", "available_at"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    edge_key: Mapped[str] = mapped_column(String(64))
    chain: Mapped[str] = mapped_column(String(16))
    src: Mapped[str] = mapped_column(String(64))
    dst: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(24))   # funding direct_transfer coordinated_entry synchronized_exit dev_funding
    confidence: Mapped[float] = mapped_column(Float)
    event_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)   # on chain
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))                       # Sirb knew it
    source: Mapped[str] = mapped_column(String(24))
    evidence: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)  # refs: tx hashes, tokens, ids
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SmCluster(Base):
    """One cluster in one versioned clustering snapshot."""

    __tablename__ = "intel_sm_clusters"
    __table_args__ = (UniqueConstraint("chain", "algo_version", "as_of", "cluster_key", name="uq_intel_sm_cluster"),
                      Index("ix_intel_sm_cluster_asof", "chain", "as_of"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    chain: Mapped[str] = mapped_column(String(16))
    algo_version: Mapped[str] = mapped_column(String(24))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    cluster_key: Mapped[str] = mapped_column(String(64))     # sha256 of the sorted members
    size: Mapped[int] = mapped_column(Integer)
    members: Mapped[list[Any]] = mapped_column(JSON)
    confidence: Mapped[float] = mapped_column(Float)
    evidence: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    change: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)    # new | same | merge | split
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SmWalletEntry(Base):
    """Outcome attribution: one tracked wallet buy, what was known at that time, and its research event."""

    __tablename__ = "intel_sm_wallet_entries"
    __table_args__ = (UniqueConstraint("entry_key", name="uq_intel_sm_entry_key"),
                      Index("ix_intel_sm_entry_wallet", "chain", "wallet"),
                      Index("ix_intel_sm_entry_token", "chain", "token_address"),
                      Index("ix_intel_sm_entry_detected", "detected_at"))       # copy-outcome backlog

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    entry_key: Mapped[str] = mapped_column(String(64))       # sha256(chain|wallet|token|tx_hash)
    chain: Mapped[str] = mapped_column(String(16))
    wallet: Mapped[str] = mapped_column(String(64))
    token_address: Mapped[str] = mapped_column(String(64))
    tx_hash: Mapped[str] = mapped_column(String(128))
    trade_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    wallet_state: Mapped[str | None] = mapped_column(String(16), nullable=True)   # registry state at detection
    eligible: Mapped[bool] = mapped_column(Boolean, default=False)
    v1_registry: Mapped[bool | None] = mapped_column(Boolean, nullable=True)       # enabled in V1 at that time
    score_at_entry: Mapped[float | None] = mapped_column(Float, nullable=True)
    cluster_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    nth_entry: Mapped[int] = mapped_column(Integer, default=1)        # 1 = the wallet's first buy of this token
    size_usd: Mapped[Decimal | None] = mapped_column(Dec(28, 8), nullable=True)
    price_usd: Mapped[Decimal | None] = mapped_column(Dec(), nullable=True)
    liquidity_usd: Mapped[Decimal | None] = mapped_column(Dec(28, 8), nullable=True)
    feature_snapshot_id: Mapped[int | None] = mapped_column(
        ForeignKey("intel_feature_snapshots.id", ondelete="SET NULL"), nullable=True)
    signal_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("intel_signal_events.id", ondelete="SET NULL"), nullable=True)
    copy_outcomes: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SmTokenScore(Base):
    """Shadow Smart Money Score V2 for a candidate snapshot, next to the V1 smart-money component."""

    __tablename__ = "intel_sm_token_scores"
    __table_args__ = (UniqueConstraint("score_key", name="uq_intel_sm_ts_key"),
                      Index("ix_intel_sm_ts_token_time", "chain", "token_address", "observed_at"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    score_key: Mapped[str] = mapped_column(String(64))
    chain: Mapped[str] = mapped_column(String(16))
    token_address: Mapped[str] = mapped_column(String(64))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    version: Mapped[str] = mapped_column(String(24))
    feature_snapshot_id: Mapped[int | None] = mapped_column(
        ForeignKey("intel_feature_snapshots.id", ondelete="SET NULL"), nullable=True)
    v1_points: Mapped[float | None] = mapped_column(Float, nullable=True)
    v1_hits: Mapped[int | None] = mapped_column(Integer, nullable=True)
    v2_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    components: Mapped[dict[str, Any]] = mapped_column(JSON)
    accumulation: Mapped[dict[str, Any]] = mapped_column(JSON)
    evidence: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SmInsiderSignal(Base):
    """A developer / insider risk indicator for a token, with confidence and evidence (not an accusation)."""

    __tablename__ = "intel_sm_insider_signals"
    __table_args__ = (UniqueConstraint("signal_key", name="uq_intel_sm_ins_key"),
                      Index("ix_intel_sm_ins_token", "chain", "token_address"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    signal_key: Mapped[str] = mapped_column(String(64))
    chain: Mapped[str] = mapped_column(String(16))
    token_address: Mapped[str] = mapped_column(String(64))
    indicator: Mapped[str] = mapped_column(String(32))
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    confidence: Mapped[str] = mapped_column(String(8))       # low | medium | high
    evidence: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
