"""Alpha V2 research tables (intel_av2_*), additive. Written only by the research worker; read by the admin research
API. No trading code reads them."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Float, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.intel.early.models import Price
from app.intel.models import BigId, Dec
from app.models import Base, utcnow


class Av2Config(Base):
    """Every scoring configuration that ever produced an evaluation (content-addressed; never edited)."""

    __tablename__ = "intel_av2_configs"
    __table_args__ = (UniqueConstraint("config_hash", name="uq_intel_av2_cfg_hash"),)

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    config_id: Mapped[str] = mapped_column(String(32))
    version: Mapped[str] = mapped_column(String(16))
    config_hash: Mapped[str] = mapped_column(String(16))
    label: Mapped[str] = mapped_column(String(120))
    effective_from: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    body: Mapped[dict[str, Any]] = mapped_column(JSON)
    first_used_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Av2Evaluation(Base):
    """One candidate at one moment: every dimension, raw features, gates, ablations and the explanation."""

    __tablename__ = "intel_av2_evaluations"
    __table_args__ = (UniqueConstraint("eval_key", name="uq_intel_av2_eval_key"),
                      Index("ix_intel_av2_eval_token", "chain", "token_address", "as_of"),
                      Index("ix_intel_av2_eval_time", "as_of"),
                      Index("ix_intel_av2_eval_decision", "decision", "as_of"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    eval_key: Mapped[str] = mapped_column(String(64))
    chain: Mapped[str] = mapped_column(String(16))
    token_address: Mapped[str] = mapped_column(String(64))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    config_id: Mapped[str] = mapped_column(String(32))
    config_hash: Mapped[str] = mapped_column(String(16))
    versions: Mapped[dict[str, Any]] = mapped_column(JSON)
    decision: Mapped[str] = mapped_column(String(28))
    phase: Mapped[str] = mapped_column(String(28))
    phase_confidence: Mapped[float] = mapped_column(Float, default=0.0)
    regime: Mapped[str | None] = mapped_column(String(20), nullable=True)
    opportunity_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    smart_money_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    entry_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    entry_class: Mapped[str | None] = mapped_column(String(28), nullable=True)
    liquidity_execution_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    execution_status: Mapped[str | None] = mapped_column(String(12), nullable=True)
    risk_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    data_confidence: Mapped[float] = mapped_column(Float, default=0.0)
    freshness_state: Mapped[str | None] = mapped_column(String(12), nullable=True)
    extension_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    v1_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    early_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    round_trip_cost_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_usd: Mapped[Decimal | None] = mapped_column(Price(), nullable=True)        # chart price, NUMERIC(60,40)
    liquidity_usd: Mapped[Decimal | None] = mapped_column(Dec(28, 8), nullable=True)
    # the immutable point-in-time input snapshot the evaluation was computed from, and its hash: re-running
    # evaluate() on `inputs` with the same config reproduces every stored output
    inputs: Mapped[dict[str, Any]] = mapped_column(JSON)
    inputs_hash: Mapped[str] = mapped_column(String(64))
    features: Mapped[dict[str, Any]] = mapped_column(JSON)
    components: Mapped[dict[str, Any]] = mapped_column(JSON)       # every dimension's full output
    gates: Mapped[dict[str, Any]] = mapped_column(JSON)
    ablations: Mapped[dict[str, Any]] = mapped_column(JSON)
    reason_codes: Mapped[list[Any]] = mapped_column(JSON)
    explanation: Mapped[dict[str, Any]] = mapped_column(JSON)
    signal_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)          # intel_av2_signals.id
    population_event_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)  # intel_signal_events.id
    sample_weight: Mapped[float | None] = mapped_column(Float, nullable=True)          # 1 / sampling rate if sampled
    live_execution: Mapped[bool] = mapped_column(Boolean, default=False)                # always False (audited)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Av2Episode(Base):
    """A research signal episode for one token. `status` is the current state; every change is an append-only
    Av2Transition. A terminal episode (EXPIRED / INVALIDATED) is never reopened: fresh evidence starts a new one."""

    __tablename__ = "intel_av2_signals"
    __table_args__ = (UniqueConstraint("chain", "token_address", "episode", name="uq_intel_av2_sig_ep"),
                      Index("ix_intel_av2_sig_status", "status", "updated_at"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    chain: Mapped[str] = mapped_column(String(16))
    token_address: Mapped[str] = mapped_column(String(64))
    episode: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(16))     # DETECTED | CONFIRMED | CANDIDATE | WAITING | EXPIRED | INVALIDATED
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    terminal_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    first_eval_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_eval_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    candidate_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    signal_event_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)   # price / liq / phase / risk at creation
    live_execution: Mapped[bool] = mapped_column(Boolean, default=False)


class Av2Transition(Base):
    """Append-only signal lifecycle history. A decision is never rewritten: every status change is a new row."""

    __tablename__ = "intel_av2_transitions"
    __table_args__ = (UniqueConstraint("transition_key", name="uq_intel_av2_tr_key"),
                      Index("ix_intel_av2_tr_signal", "signal_id", "at"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    transition_key: Mapped[str] = mapped_column(String(64))
    signal_id: Mapped[int] = mapped_column(BigInteger)
    from_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    to_status: Mapped[str] = mapped_column(String(16))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    eval_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reasons: Mapped[list[Any]] = mapped_column(JSON, default=list)


class Av2PhaseTransition(Base):
    __tablename__ = "intel_av2_phase_transitions"
    __table_args__ = (UniqueConstraint("chain", "token_address", "at", "version", name="uq_intel_av2_ph"),
                      Index("ix_intel_av2_ph_token", "chain", "token_address", "at"))

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    chain: Mapped[str] = mapped_column(String(16))
    token_address: Mapped[str] = mapped_column(String(64))
    from_phase: Mapped[str | None] = mapped_column(String(28), nullable=True)
    to_phase: Mapped[str] = mapped_column(String(28))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    confidence: Mapped[float] = mapped_column(Float)
    evidence: Mapped[list[Any]] = mapped_column(JSON, default=list)
    missing: Mapped[list[Any]] = mapped_column(JSON, default=list)
    version: Mapped[str] = mapped_column(String(24))


class Av2Regime(Base):
    __tablename__ = "intel_av2_regimes"
    __table_args__ = (UniqueConstraint("chain", "bucket_start", "version", name="uq_intel_av2_rg"),)

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    chain: Mapped[str] = mapped_column(String(16))
    bucket_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    version: Mapped[str] = mapped_column(String(24))
    regime: Mapped[str] = mapped_column(String(20))
    confidence: Mapped[float] = mapped_column(Float)
    evidence: Mapped[dict[str, Any]] = mapped_column(JSON)
    missing: Mapped[list[Any]] = mapped_column(JSON)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
