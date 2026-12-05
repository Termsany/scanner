"""SQLAlchemy 2.0 ORM models (async-compatible, works on SQLite and PostgreSQL)."""

from __future__ import annotations

import enum
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy import text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _enum_values(enum_cls: type[enum.Enum]) -> list[str]:
    """Store enum *values* (e.g. 'STRONG_ALPHA') rather than member names."""
    return [m.value for m in enum_cls]


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSON, list[Any]: JSON}


class Chain(str, enum.Enum):
    solana = "solana"
    ethereum = "ethereum"
    base = "base"
    bsc = "bsc"


class Badge(str, enum.Enum):
    strong_alpha = "STRONG_ALPHA"   # 80-100
    moderate = "MODERATE"           # 60-79
    high_risk = "HIGH_RISK"         # < 60


class Token(Base):
    """One row per (chain, token address). Holds the *latest* market snapshot
    and denormalised score/security columns so list queries need no joins."""

    __tablename__ = "tokens"
    __table_args__ = (
        UniqueConstraint("chain", "address", name="uq_token_chain_address"),
        Index("ix_tokens_score", "alpha_score"),
        Index("ix_tokens_liquidity", "liquidity_usd"),
        Index("ix_tokens_volume_h24", "volume_h24"),
        Index("ix_tokens_pair_created", "pair_created_at"),
        Index("ix_tokens_chain_score", "chain", "alpha_score"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chain: Mapped[Chain] = mapped_column(Enum(Chain, native_enum=False, length=16, values_callable=_enum_values))
    address: Mapped[str] = mapped_column(String(64))
    symbol: Mapped[str] = mapped_column(String(64), default="")
    name: Mapped[str] = mapped_column(String(128), default="")
    image_url: Mapped[str | None] = mapped_column(String(512))

    # Primary (most liquid) pair
    pair_address: Mapped[str | None] = mapped_column(String(128))
    dex_id: Mapped[str | None] = mapped_column(String(64))
    pair_url: Mapped[str | None] = mapped_column(String(512))
    quote_symbol: Mapped[str | None] = mapped_column(String(32))
    pair_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Market metrics (latest)
    price_usd: Mapped[float | None] = mapped_column(Float)
    price_change_m5: Mapped[float | None] = mapped_column(Float)
    price_change_h1: Mapped[float | None] = mapped_column(Float)
    price_change_h6: Mapped[float | None] = mapped_column(Float)
    price_change_h24: Mapped[float | None] = mapped_column(Float)
    liquidity_usd: Mapped[float | None] = mapped_column(Float)
    volume_m5: Mapped[float | None] = mapped_column(Float)
    volume_h1: Mapped[float | None] = mapped_column(Float)
    volume_h6: Mapped[float | None] = mapped_column(Float)
    volume_h24: Mapped[float | None] = mapped_column(Float)
    buys_m5: Mapped[int | None] = mapped_column(Integer)
    sells_m5: Mapped[int | None] = mapped_column(Integer)
    buys_h1: Mapped[int | None] = mapped_column(Integer)
    sells_h1: Mapped[int | None] = mapped_column(Integer)
    buys_h24: Mapped[int | None] = mapped_column(Integer)
    sells_h24: Mapped[int | None] = mapped_column(Integer)
    fdv: Mapped[float | None] = mapped_column(Float)
    market_cap: Mapped[float | None] = mapped_column(Float)
    boosts_active: Mapped[int] = mapped_column(Integer, default=0)
    discovery_sources: Mapped[list[Any]] = mapped_column(JSON, default=list)

    # Denormalised security flags for table badges / filtering
    is_honeypot: Mapped[bool | None] = mapped_column(Boolean)
    is_mintable: Mapped[bool | None] = mapped_column(Boolean)
    is_freezable: Mapped[bool | None] = mapped_column(Boolean)
    lp_locked_pct: Mapped[float | None] = mapped_column(Float)
    top10_holders_pct: Mapped[float | None] = mapped_column(Float)
    buy_tax: Mapped[float | None] = mapped_column(Float)
    sell_tax: Mapped[float | None] = mapped_column(Float)

    # Latest score
    alpha_score: Mapped[int] = mapped_column(Integer, default=0)
    badge: Mapped[Badge] = mapped_column(Enum(Badge, native_enum=False, length=16, values_callable=_enum_values), default=Badge.high_risk)
    smart_money_hits: Mapped[int] = mapped_column(Integer, default=0)

    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_scanned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    security: Mapped[SecurityAudit | None] = relationship(
        back_populates="token", uselist=False, cascade="all, delete-orphan", lazy="raise"
    )
    scores: Mapped[list[ScoreRecord]] = relationship(
        back_populates="token", cascade="all, delete-orphan", lazy="raise", order_by="ScoreRecord.scored_at.desc()"
    )
    snapshots: Mapped[list[MarketSnapshot]] = relationship(
        back_populates="token", cascade="all, delete-orphan", lazy="raise"
    )
    signals: Mapped[list[Signal]] = relationship(back_populates="token", cascade="all, delete-orphan", lazy="raise")


class SecurityAudit(Base):
    """Latest normalised security report for a token (1:1 with Token)."""

    __tablename__ = "security_audits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token_id: Mapped[int] = mapped_column(ForeignKey("tokens.id", ondelete="CASCADE"), unique=True)
    providers: Mapped[list[Any]] = mapped_column(JSON, default=list)  # ["goplus", "rugcheck"]

    is_honeypot: Mapped[bool | None] = mapped_column(Boolean)
    is_mintable: Mapped[bool | None] = mapped_column(Boolean)
    is_freezable: Mapped[bool | None] = mapped_column(Boolean)
    is_open_source: Mapped[bool | None] = mapped_column(Boolean)
    is_proxy: Mapped[bool | None] = mapped_column(Boolean)
    owner_can_change_balance: Mapped[bool | None] = mapped_column(Boolean)
    hidden_owner: Mapped[bool | None] = mapped_column(Boolean)
    cannot_sell_all: Mapped[bool | None] = mapped_column(Boolean)
    transfer_pausable: Mapped[bool | None] = mapped_column(Boolean)
    buy_tax: Mapped[float | None] = mapped_column(Float)    # percent 0-100
    sell_tax: Mapped[float | None] = mapped_column(Float)   # percent 0-100
    lp_locked_pct: Mapped[float | None] = mapped_column(Float)      # percent 0-100 (locked + burned)
    top10_holders_pct: Mapped[float | None] = mapped_column(Float)  # percent 0-100, LP/burn excluded
    holder_count: Mapped[int | None] = mapped_column(Integer)
    creator_pct: Mapped[float | None] = mapped_column(Float)
    rugcheck_score: Mapped[float | None] = mapped_column(Float)
    risks: Mapped[list[Any]] = mapped_column(JSON, default=list)       # [{"name","level","description"}]
    top_holders: Mapped[list[Any]] = mapped_column(JSON, default=list) # [{"address","pct","tag"}]
    raw: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)    # provider payloads for audit trail

    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    token: Mapped[Token] = relationship(back_populates="security", lazy="raise")


class ScoreRecord(Base):
    """Append-only score history (drives score sparkline + backtesting)."""

    __tablename__ = "score_records"
    __table_args__ = (Index("ix_score_records_token_time", "token_id", "scored_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token_id: Mapped[int] = mapped_column(ForeignKey("tokens.id", ondelete="CASCADE"))
    total: Mapped[int] = mapped_column(Integer)
    security: Mapped[float] = mapped_column(Float)
    momentum: Mapped[float] = mapped_column(Float)
    smart_money: Mapped[float] = mapped_column(Float)
    badge: Mapped[Badge] = mapped_column(Enum(Badge, native_enum=False, length=16, values_callable=_enum_values))
    breakdown: Mapped[dict[str, Any]] = mapped_column(JSON)   # full ScoreBreakdown JSON
    scored_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    token: Mapped[Token] = relationship(back_populates="scores", lazy="raise")


class MarketSnapshot(Base):
    """Per-cycle market snapshot (fallback chart series + historical analytics)."""

    __tablename__ = "market_snapshots"
    __table_args__ = (Index("ix_market_snapshots_token_time", "token_id", "captured_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token_id: Mapped[int] = mapped_column(ForeignKey("tokens.id", ondelete="CASCADE"))
    price_usd: Mapped[float | None] = mapped_column(Float)
    liquidity_usd: Mapped[float | None] = mapped_column(Float)
    volume_h1: Mapped[float | None] = mapped_column(Float)
    market_cap: Mapped[float | None] = mapped_column(Float)
    buys_h1: Mapped[int | None] = mapped_column(Integer)
    sells_h1: Mapped[int | None] = mapped_column(Integer)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    token: Mapped[Token] = relationship(back_populates="snapshots", lazy="raise")


class Signal(Base):
    """A high-score detection pushed to WebSocket / Telegram."""

    __tablename__ = "signals"
    __table_args__ = (Index("ix_signals_created", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token_id: Mapped[int] = mapped_column(ForeignKey("tokens.id", ondelete="CASCADE"))
    score: Mapped[int] = mapped_column(Integer)
    badge: Mapped[Badge] = mapped_column(Enum(Badge, native_enum=False, length=16, values_callable=_enum_values))
    price_usd: Mapped[float | None] = mapped_column(Float)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)    # LiveSignal JSON as broadcast
    # Top holders at signal time (wallet addresses), used by smart-wallet discovery.
    holders: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)
    telegram_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    token: Mapped[Token] = relationship(back_populates="signals", lazy="raise")


class WalletSource(str, enum.Enum):
    manual = "manual"   # added by the operator (CLI or data/smart_wallets.json)
    auto = "auto"       # discovered from holders of tokens that rallied after a signal
    birdeye = "birdeye" # profitable traders found and verified with the Birdeye API
    scout = "scout"     # wallet scout paper trial (app/wallet_scout.py); no alerts, not scored


class SmartWallet(Base):
    """Tracked wallets. A token held by an enabled wallet earns the 15-point smart-wallet component."""

    __tablename__ = "smart_wallets"
    __table_args__ = (UniqueConstraint("chain", "address", name="uq_smart_wallet_chain_address"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chain: Mapped[Chain] = mapped_column(Enum(Chain, native_enum=False, length=16, values_callable=_enum_values))
    address: Mapped[str] = mapped_column(String(64))
    label: Mapped[str] = mapped_column(String(128), default="")
    source: Mapped[WalletSource] = mapped_column(
        Enum(WalletSource, native_enum=False, length=16, values_callable=_enum_values)
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # Set when the operator disables a wallet: auto-discovery never re-enables it.
    disabled_by_user: Mapped[bool] = mapped_column(Boolean, default=False)

    # Auto-discovery stats (also maintained for manual wallets, for information)
    wins: Mapped[int] = mapped_column(Integer, default=0)          # winner tokens it held at signal time
    appearances: Mapped[int] = mapped_column(Integer, default=0)   # signalled tokens it held
    win_tokens: Mapped[list[Any]] = mapped_column(JSON, default=list)  # [{"symbol","address","gain_pct"}]
    # Verified performance (Birdeye wallet PnL summary): {"win_rate","realized_usd_30d","trades_30d",...}
    stats: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    # Operator's buy-alert watchlist (Telegram). Independent of `enabled`, which controls scoring:
    # a tracked wallet can be any address, smart or not. Nullable so it can be added to live tables.
    track_buys: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class PriceAlert(Base):
    """A Telegram price alert (user's request 2026-11-30): fires once when the coin's price crosses target_usd."""

    __tablename__ = "price_alerts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chat_id: Mapped[str] = mapped_column(String(64), index=True)
    token_address: Mapped[str] = mapped_column(String(64))
    symbol: Mapped[str] = mapped_column(String(64), default="")
    direction: Mapped[str] = mapped_column(String(8))            # above | below
    target_usd: Mapped[float] = mapped_column(Float)
    price_at_set: Mapped[float] = mapped_column(Float)
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    triggered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    triggered_price: Mapped[float | None] = mapped_column(Float, nullable=True)


class GradPrice(Base):
    """A pump.fun coin's price around its graduation (user's request 2026-11-26: BOOST Mode buys ~17.6 SOL of the
    coin over the 5 minutes after it moves to PumpSwap; does the price follow?). prices: {"seconds after": USD}."""

    __tablename__ = "grad_prices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mint: Mapped[str] = mapped_column(String(64), index=True)
    symbol: Mapped[str] = mapped_column(String(64), default="")
    grad_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    secs_to_grad: Mapped[float | None] = mapped_column(Float, nullable=True)     # launch -> graduation
    curve_price_usd: Mapped[float | None] = mapped_column(Float, nullable=True)  # last price on the curve
    sol_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    prices: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class PaperPosition(Base):
    """A simulated trade (no real money). One open position per strategy and token at a time."""

    __tablename__ = "paper_positions"
    __table_args__ = (
        Index("ix_paper_strategy_status", "strategy", "status"),
        Index("ix_paper_entry_time", "entry_time"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy: Mapped[str] = mapped_column(String(32))
    chain: Mapped[Chain] = mapped_column(Enum(Chain, native_enum=False, length=16, values_callable=_enum_values))
    token_address: Mapped[str] = mapped_column(String(64))
    symbol: Mapped[str] = mapped_column(String(64), default="")
    trigger: Mapped[str] = mapped_column(String(160), default="")      # e.g. "auto 2/3 bought $380", "score 86"
    # what the token looked like when we bought (curve strategies): speed, dev, recent buying, socials
    features: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    trigger_wallet: Mapped[str | None] = mapped_column(String(64))     # wallet_follow: exit when it sells
    status: Mapped[str] = mapped_column(String(8), default="open")    # open | closed
    size_usd: Mapped[float] = mapped_column(Float)
    entry_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    entry_price: Mapped[float] = mapped_column(Float)                 # market price at the trigger
    fill_price: Mapped[float] = mapped_column(Float)                  # after simulated slippage + fees
    tp_pct: Mapped[float] = mapped_column(Float)
    sl_pct: Mapped[float] = mapped_column(Float)
    max_hold_minutes: Mapped[int] = mapped_column(Integer)
    last_price: Mapped[float | None] = mapped_column(Float)
    last_priced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    peak_pct: Mapped[float | None] = mapped_column(Float)             # vs market entry price
    trough_pct: Mapped[float | None] = mapped_column(Float)
    exit_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    exit_price: Mapped[float | None] = mapped_column(Float)           # market price at exit
    exit_reason: Mapped[str | None] = mapped_column(String(24))       # take_profit | stop_loss | time | leader_sold | no_price
    pnl_usd: Mapped[float | None] = mapped_column(Float)              # net of simulated costs
    pnl_pct: Mapped[float | None] = mapped_column(Float)
    # wallet_mirror: partial exits that copy the leader's sells
    remaining_frac: Mapped[float | None] = mapped_column(Float, nullable=True, default=1.0)
    proceeds_usd: Mapped[float | None] = mapped_column(Float, nullable=True, default=0.0)
    leader_trade_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # last leader sell copied
    exit_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)   # live-rule paper: follow | half


class LivePosition(Base):
    """A real (or dry-run) copy trade of a leader wallet on Solana."""

    __tablename__ = "live_positions"
    __table_args__ = (Index("ix_live_status", "status"), Index("ix_live_opened", "opened_at"))

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    mode: Mapped[str] = mapped_column(String(8))                        # dry | live
    account: Mapped[str | None] = mapped_column(String(32), nullable=True)  # trading wallet; NULL = "main"
    token_address: Mapped[str] = mapped_column(String(64))
    symbol: Mapped[str] = mapped_column(String(64), default="")
    leader_wallet: Mapped[str] = mapped_column(String(64))
    leader_trade_id: Mapped[int] = mapped_column(Integer)               # last leader trade acted on
    status: Mapped[str] = mapped_column(String(8), default="open")      # open | closed | failed
    cost_usd: Mapped[float] = mapped_column(Float)
    sol_spent: Mapped[float] = mapped_column(Float, default=0.0)
    tokens_raw: Mapped[str] = mapped_column(String(40), default="0")    # still held (raw units)
    tokens_bought_raw: Mapped[str] = mapped_column(String(40), default="0")
    proceeds_sol: Mapped[float] = mapped_column(Float, default=0.0)
    proceeds_usd: Mapped[float] = mapped_column(Float, default=0.0)
    pnl_usd: Mapped[float | None] = mapped_column(Float)
    buy_signature: Mapped[str | None] = mapped_column(String(128))
    fills: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)  # [{side, sig, sol, tokens_raw, usd, at}]
    exit_reason: Mapped[str | None] = mapped_column(String(24))
    error: Mapped[str | None] = mapped_column(String(300))
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Owner asked to sell this share by hand (dashboard / Telegram); the worker executes and clears it
    manual_sell_frac: Mapped[float | None] = mapped_column(Float, nullable=True)
    # The owner's own target for this position (set on /live): sell target_share of what is left once the
    # price is up target_pct over our average entry price; stop_pct (negative) sells everything.
    target_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    target_share: Mapped[float | None] = mapped_column(Float, nullable=True)
    stop_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Or by the coin's price (USD per token): sell target_share at target_price, everything at stop_price.
    target_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    stop_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    # The owner manages this position: no bot rule sells it (leader sells, 2x, quick exit, max hold, time stop),
    # only the owner's target / stop or a sell from the page.
    hands_off: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    sell_by: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)   # sell all at this time
    # curve trades that ride graduation (curve_70_organic): from trail_from (the graduation price, USD per token)
    # on, sell everything trail_pct % under the highest price since (trail_peak)
    trail_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    trail_from: Mapped[float | None] = mapped_column(Float, nullable=True)
    trail_peak: Mapped[float | None] = mapped_column(Float, nullable=True)


class PriceOrder(Base):
    """The owner's price order (/live, Orders tab): buy a coin once its price reaches a level, like a limit /
    stop order on an exchange. The worker watches it, buys through the best route when it triggers, and the
    position it opens is owner-managed with the order's own sell price / stop price attached."""

    __tablename__ = "price_orders"
    __table_args__ = (Index("ix_price_orders_status", "status"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account: Mapped[str] = mapped_column(String(32))
    mode: Mapped[str] = mapped_column(String(8))                      # dry | live
    mint: Mapped[str] = mapped_column(String(64))
    symbol: Mapped[str] = mapped_column(String(64), default="")
    condition: Mapped[str] = mapped_column(String(8))                 # below: buy the dip | above: buy the breakout
    trigger_price: Mapped[float] = mapped_column(Float)               # USD per token
    amount_usd: Mapped[float] = mapped_column(Float)
    max_over_pct: Mapped[float] = mapped_column(Float, default=5.0)   # never pay more than trigger + this %
    then_target_price: Mapped[float | None] = mapped_column(Float, nullable=True)   # sell then_target_share here
    then_target_share: Mapped[float | None] = mapped_column(Float, nullable=True)
    then_stop_price: Mapped[float | None] = mapped_column(Float, nullable=True)     # sell everything at / below
    status: Mapped[str] = mapped_column(String(10), default="open")   # open | filled | cancelled | expired | failed
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    position_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SignalOutcome(Base):
    """What happened after a signal, from GeckoTerminal 15-minute candles of its pool (so tokens that crashed
    out of the scanner's filters are still measured: no survivorship bias)."""

    __tablename__ = "signal_outcomes"
    __table_args__ = (Index("ix_signal_outcomes_signal_time", "signal_time"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    signal_id: Mapped[int] = mapped_column(ForeignKey("signals.id", ondelete="CASCADE"), unique=True)
    chain: Mapped[Chain] = mapped_column(Enum(Chain, native_enum=False, length=16, values_callable=_enum_values))
    symbol: Mapped[str] = mapped_column(String(64), default="")
    token_address: Mapped[str] = mapped_column(String(64))
    score: Mapped[int] = mapped_column(Integer)
    signal_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    entry_price: Mapped[float | None] = mapped_column(Float)
    r_1h: Mapped[float | None] = mapped_column(Float)        # % change vs entry
    r_6h: Mapped[float | None] = mapped_column(Float)
    r_24h: Mapped[float | None] = mapped_column(Float)
    peak_pct: Mapped[float | None] = mapped_column(Float)    # best high within 24h (or so far)
    trough_pct: Mapped[float | None] = mapped_column(Float)  # worst low within 24h (or so far)
    peak_minutes: Mapped[int | None] = mapped_column(Integer)
    horizon_hours: Mapped[int] = mapped_column(Integer, default=0)  # 0 / 1 / 6 / 24: horizons measured so far
    source: Mapped[str | None] = mapped_column(String(16), nullable=True)  # snapshots | candles
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(String(160))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class WalletTrade(Base):
    """A buy by a tracked wallet, detected on-chain. Delivered to Telegram once (telegram_sent claim)."""

    __tablename__ = "wallet_trades"
    __table_args__ = (
        UniqueConstraint("chain", "tx_hash", "token_address", name="uq_wallet_trade"),
        Index("ix_wallet_trades_detected", "detected_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chain: Mapped[Chain] = mapped_column(Enum(Chain, native_enum=False, length=16, values_callable=_enum_values))
    wallet: Mapped[str] = mapped_column(String(64))
    wallet_label: Mapped[str] = mapped_column(String(128), default="")
    token_address: Mapped[str] = mapped_column(String(64))
    symbol: Mapped[str] = mapped_column(String(64), default="")
    name: Mapped[str] = mapped_column(String(128), default="")
    tx_hash: Mapped[str] = mapped_column(String(128))
    amount: Mapped[float] = mapped_column(Float, default=0.0)
    usd_value: Mapped[float | None] = mapped_column(Float)
    price_usd: Mapped[float | None] = mapped_column(Float)
    liquidity_usd: Mapped[float | None] = mapped_column(Float)
    market_cap: Mapped[float | None] = mapped_column(Float)
    pair_url: Mapped[str | None] = mapped_column(String(512))
    alpha_score: Mapped[int | None] = mapped_column(Integer)
    first_buy: Mapped[bool] = mapped_column(Boolean, default=True)   # first time this wallet bought it
    # Sells (nullable so they can be added to the live table; NULL side = buy, rows predating sells)
    side: Mapped[str | None] = mapped_column(String(8), nullable=True, default="buy")        # buy | sell
    kind: Mapped[str | None] = mapped_column(String(16), nullable=True, default="buy")       # buy | sell | transfer
    remaining_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    pct_sold: Mapped[float | None] = mapped_column(Float, nullable=True)
    cost_basis_usd: Mapped[float | None] = mapped_column(Float, nullable=True)   # avg buy price per token
    pnl_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    pnl_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    block_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    telegram_sent: Mapped[bool] = mapped_column(Boolean, default=False)


class CurveCustom(Base):
    """A curve paper strategy the owner made on /paper: buy at `level` % sold, sell by its own exits."""

    __tablename__ = "curve_custom"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(40), default="")          # cc<id>: the paper strategy name
    level: Mapped[float] = mapped_column(Float)                        # buy the first time the curve is this % sold
    exit_at: Mapped[float | None] = mapped_column(Float, nullable=True)   # sell all once it is this % sold
    tp_pct: Mapped[float | None] = mapped_column(Float, nullable=True)    # sell all once the price is up this %
    half_at: Mapped[float | None] = mapped_column(Float, nullable=True)   # sell half at +this %, then stop at entry
    sl_pct: Mapped[float | None] = mapped_column(Float, nullable=True)    # stop loss (negative %), None = none
    skip_drop: Mapped[float | None] = mapped_column(Float, nullable=True)  # skip the buy if it fell this % first
    max_secs: Mapped[float | None] = mapped_column(Float, nullable=True)   # skip a token slower than this to the level
    skip_backslide: Mapped[bool | None] = mapped_column(Boolean, nullable=True)  # skip if the curve slid back first
    grad_trail: Mapped[float | None] = mapped_column(Float, nullable=True)  # at graduation keep riding: sell this % off
                                                                            # the high (None = sell at graduation)
    size_usd: Mapped[float] = mapped_column(Float, default=10.0)
    max_hold_min: Mapped[float] = mapped_column(Float, default=60.0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TrackerCursor(Base):
    """Where each tracker stream stopped (Solana: last signature per wallet; EVM: last block per chain)."""

    __tablename__ = "tracker_cursors"

    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    value: Mapped[str] = mapped_column(String(160))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class WalletCandidate(Base):
    """Wallet scout (app/wallet_scout.py): found -> scored (strict filter) -> paper trial -> passed / failed.
    The operator adds passed wallets to an account by hand; nothing is ever copied from here automatically."""

    __tablename__ = "wallet_candidates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    address: Mapped[str] = mapped_column(String(64), unique=True)
    source: Mapped[str] = mapped_column(String(64), default="")
    hits: Mapped[int] = mapped_column(Integer, default=0)            # winner tokens it bought early
    status: Mapped[str] = mapped_column(String(16), default="new")   # new|rejected|trial|passed|failed|added
    reason: Mapped[str] = mapped_column(String(240), default="")
    metrics: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    trial: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    found_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    scored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    trial_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    trial_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class WalletScore(Base):
    """Scorecard of any wallet (app/wallet_scout.score_wallet): the strict filter's numbers and every check, kept so
    /admin can show the copied wallets and any address the operator looks up without asking Helius again."""

    __tablename__ = "wallet_scores"

    address: Mapped[str] = mapped_column(String(64), primary_key=True)
    metrics: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    checks: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)
    passed: Mapped[bool] = mapped_column(Boolean, default=False)
    reason: Mapped[str] = mapped_column(String(240), default="")
    scored_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class BirdeyeCall(Base):
    """One row per Birdeye request: enforces the daily budget (free plan: ~1,000 calls / month)."""

    __tablename__ = "birdeye_calls"
    __table_args__ = (Index("ix_birdeye_calls_created", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    endpoint: Mapped[str] = mapped_column(String(64))
    chain: Mapped[str] = mapped_column(String(16))
    status: Mapped[int] = mapped_column(Integer, default=0)   # HTTP status, 0 = network error
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TraderCandidate(Base):
    """A wallet seen as a profitable trader, waiting for (or holding the result of) verification."""

    __tablename__ = "trader_candidates"
    __table_args__ = (UniqueConstraint("chain", "address", name="uq_trader_candidate"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chain: Mapped[Chain] = mapped_column(Enum(Chain, native_enum=False, length=16, values_callable=_enum_values))
    address: Mapped[str] = mapped_column(String(64))
    origins: Mapped[list[Any]] = mapped_column(JSON, default=list)     # ["gainers_1W", "winner:<symbol>"]
    winner_hits: Mapped[list[Any]] = mapped_column(JSON, default=list) # [{"symbol","address","pnl_usd"}]
    best_pnl_usd: Mapped[float] = mapped_column(Float, default=0.0)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    qualified: Mapped[bool] = mapped_column(Boolean, default=False)
    reject_reason: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TraderTokenFetch(Base):
    """Winner tokens whose top traders were already pulled (each costs one Birdeye call)."""

    __tablename__ = "trader_token_fetches"
    __table_args__ = (UniqueConstraint("chain", "token_address", name="uq_trader_token_fetch"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chain: Mapped[Chain] = mapped_column(Enum(Chain, native_enum=False, length=16, values_callable=_enum_values))
    token_address: Mapped[str] = mapped_column(String(64))
    traders_found: Mapped[int] = mapped_column(Integer, default=0)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ScannerRun(Base):
    """One row per scan cycle — powers the 'Scanner Status' KPI and ops monitoring."""

    __tablename__ = "scanner_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    candidates: Mapped[int] = mapped_column(Integer, default=0)
    passed_filters: Mapped[int] = mapped_column(Integer, default=0)
    scored: Mapped[int] = mapped_column(Integer, default=0)
    signals_emitted: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[list[Any]] = mapped_column(JSON, default=list)
    ok: Mapped[bool] = mapped_column(Boolean, default=False)


class TradingAccount(Base):
    """One copy-trading wallet with its own budget and leaders, edited from the /accounts page.

    The private key is either in the server environment (key_source "env": LIVE_PRIVATE_KEY for main,
    LIVE_PRIVATE_KEY_<NAME> otherwise) or stored here encrypted with LIVE_KEY_ENCRYPTION_KEY (key_source "db").
    """

    __tablename__ = "trading_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(32), unique=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    paused: Mapped[bool] = mapped_column(Boolean, default=False)        # no new buys; sells keep working
    key_source: Mapped[str] = mapped_column(String(8), default="env")   # env | db
    key_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    pubkey: Mapped[str | None] = mapped_column(String(64), nullable=True)
    size_usd: Mapped[float] = mapped_column(Float)
    max_open_usd: Mapped[float] = mapped_column(Float)
    max_daily_loss_usd: Mapped[float] = mapped_column(Float)
    take_capital_at_pct: Mapped[float | None] = mapped_column(Float, nullable=True)   # None = off
    max_hold_hours: Mapped[int | None] = mapped_column(Integer, nullable=True)        # None = LIVE_MAX_HOLD_HOURS
    # trade this curve rule (app/curve.py, e.g. curve_fast34) for real at size_usd; None = not (app/curve_live.py)
    curve_strategy: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # several curve rules traded for real ("curve bots" on /live): {rule: {"enabled": bool, "size_usd": float|None}}
    # None = not set up there yet (curve_strategy above, if any, is the one bot at size_usd)
    curve_bots: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    # [{"wallet", "label", "unconditional", "new_tokens_only", "size_usd"}]
    leaders: Mapped[list[Any]] = mapped_column(JSON, default=list)
    # Owner (a registered user); NULL = the operator's own account. Users never see `leaders`.
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # Admin caps on what the owner may set; NULL = no cap
    cap_size_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    cap_open_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    cap_loss_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    key_revealed: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)  # shown to owner once
    # Billing (users' accounts only): first billed period starts at billing_anchor (approval + trial);
    # billing_hwm_usd = high-water mark of cumulative realized P&L already charged a profit share on
    billing_anchor: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    billing_hwm_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    billing_hold: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)  # unpaid: no new buys
    # simulated with real quotes, never signed or sent, even when LIVE_MODE=live: what copying would really have
    # made, at our real speed and price impact (paper copies booked +48% where the same buys lost 12% for real)
    dry_run: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class User(Base):
    """Someone who registered on the site. Trades only after the operator approves them (status "active")."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    name: Mapped[str] = mapped_column(String(80), default="")
    password_hash: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(12), default="pending")    # pending | active | blocked
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Two-step codes (authenticator app). Secret encrypted with LIVE_KEY_ENCRYPTION_KEY; set up = enabled False
    totp_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    totp_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    totp_last_step: Mapped[int | None] = mapped_column(Integer, nullable=True)   # a code works only once
    # Withdrawals wait after a password reset or a 2FA reset/removal (time to notice a takeover)
    withdraw_locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # optional withdrawal address allowlist: on = withdrawals only to the user's saved, active addresses
    withdraw_allowlist_on: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    # Telegram: the user's own chat for trade notes and the daily summary (linked with a one-time /start code)
    tg_chat_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    tg_link_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tg_link_expires: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    tg_daily: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=True)
    lang: Mapped[str | None] = mapped_column(String(2), nullable=True, default="ar")   # ar | en (pages + notes)
    terms_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    role: Mapped[str | None] = mapped_column(String(12), nullable=True)   # "admin" = the operator; NULL = a user
    # Coupon: % off the monthly fee only (never the profit share). Copied from the coupon when applied;
    # coupon_months_left NULL = every month, else the number of billed months still discounted.
    coupon_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    coupon_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    coupon_months_left: Mapped[int | None] = mapped_column(Integer, nullable=True)
    coupon_applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class UserSession(Base):
    """Login session; only the SHA-256 of the cookie token is stored."""

    __tablename__ = "user_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # signed in with a second factor (two-step code or passkey); admin pages need it (ADMIN_REQUIRE_2FA)
    mfa: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)


class AuditLog(Base):
    """Who changed what: logins, approvals, settings, key reveals, withdrawals."""

    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_at", "at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    actor: Mapped[str] = mapped_column(String(80))          # admin | user:<id>
    action: Mapped[str] = mapped_column(String(40))
    target: Mapped[str] = mapped_column(String(80), default="")
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    ip: Mapped[str] = mapped_column(String(64), default="")


class PasswordReset(Base):
    """One-time password reset link; only the SHA-256 of the token is stored."""

    __tablename__ = "password_resets"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    created_by: Mapped[str] = mapped_column(String(20), default="user")   # user | admin
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Bill(Base):
    """One monthly bill of a user's account: fixed fee + profit share above the high-water mark.

    Collected in SOL from the account's own wallet. status: due | sending | paid | check | waived
    ("check": the transfer may or may not have landed; never retried automatically, the admin confirms).
    """

    __tablename__ = "bills"
    __table_args__ = (UniqueConstraint("account", "period_start", name="uq_bill_period"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account: Mapped[str] = mapped_column(String(32), index=True)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fee_usd: Mapped[float] = mapped_column(Float)                       # full monthly fee
    discount_usd: Mapped[float | None] = mapped_column(Float, nullable=True, default=0.0)   # coupon, fee only
    coupon_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    profit_pct: Mapped[float] = mapped_column(Float)
    cum_pnl_usd: Mapped[float] = mapped_column(Float)          # cumulative realized P&L at period end
    hwm_before_usd: Mapped[float] = mapped_column(Float)
    hwm_after_usd: Mapped[float] = mapped_column(Float)
    share_usd: Mapped[float] = mapped_column(Float)
    total_usd: Mapped[float] = mapped_column(Float)
    status: Mapped[str] = mapped_column(String(8), default="due")
    sol_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    sol_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    signature: Mapped[str | None] = mapped_column(String(128), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    last_try_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Coupon(Base):
    """A discount code made by the admin: `percent` off the monthly fee (never the profit share)."""

    __tablename__ = "coupons"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32), unique=True)          # stored upper case
    percent: Mapped[float] = mapped_column(Float)                       # 1-100
    months: Mapped[int | None] = mapped_column(Integer, nullable=True)  # billed months discounted; NULL = all
    max_uses: Mapped[int | None] = mapped_column(Integer, nullable=True)
    uses: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Passkey(Base):
    """A WebAuthn credential (passkey) a user signs in with. Only the public key is stored."""

    __tablename__ = "passkeys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    credential_id: Mapped[str] = mapped_column(String(512), unique=True)     # base64url
    public_key: Mapped[str] = mapped_column(Text)                            # base64url (COSE)
    sign_count: Mapped[int] = mapped_column(Integer, default=0)
    name: Mapped[str] = mapped_column(String(60), default="Passkey")
    transports: Mapped[list[Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RecoveryCode(Base):
    """One single-use two-step recovery code (app.recovery). Only a hash is stored: the code itself is shown once,
    when the set is made. A new set deletes the old one; turning two-step codes off deletes the set."""

    __tablename__ = "recovery_codes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True)      # SHA-256 of "<user id>:<code>"
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    used_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)


class Withdrawal(Base):
    """One SOL withdrawal from a trading wallet, written before anything is broadcast.

    status: pending (row written, nothing signed yet) -> sent (signed; signature and last valid block height
    stored BEFORE the broadcast) -> confirmed | failed; "unknown" = broadcast but not confirmed in time. While a row
    is pending / sent / unknown no other withdrawal from the same account can start (partial unique index, so it
    holds across processes); the next request first settles it on-chain: confirmed, failed, or expired (the
    blockhash is past its last valid height and the signature never landed, so it never can).
    """

    __tablename__ = "withdrawals"
    __table_args__ = (
        Index("uq_withdrawals_inflight", "account", unique=True,
              postgresql_where=text("status IN ('pending', 'sent', 'unknown')"),
              sqlite_where=text("status IN ('pending', 'sent', 'unknown')")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account: Mapped[str] = mapped_column(String(32), index=True)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    to_address: Mapped[str] = mapped_column(String(64))
    lamports: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(12), default="pending")
    signature: Mapped[str | None] = mapped_column(String(100), nullable=True, unique=True)
    last_valid_height: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class WithdrawAddress(Base):
    """An address a user may withdraw to (allowlist). Usable from `active_at` (added + the security cooldown);
    removed entries keep their row (removed_at) for the audit trail. One row per (user, address)."""

    __tablename__ = "withdraw_addresses"
    __table_args__ = (UniqueConstraint("user_id", "address", name="uq_withdraw_address"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    address: Mapped[str] = mapped_column(String(64))
    label: Mapped[str] = mapped_column(String(40), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    active_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


# Intelligence V2 research tables (additive `intel_*` tables) register on the same Base so init_db creates them.
from app.intel import models as _intel_models  # noqa: E402,F401
