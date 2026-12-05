"""Tap items and stored research rows -> normalized discovery events and ticks.

Event kinds: TOKEN_CREATED, POOL_CREATED, FIRST_TRADE, SWAP, LIQUIDITY_ADDED, LIQUIDITY_REMOVED,
BONDING_CURVE_PROGRESS, TOKEN_GRADUATED, WALLET_ENTRY, WALLET_EXIT.

What each source can and cannot say (never filled in when unknown):
  pumpportal create / buy / sell / migrate   no block time and no slot: event_time NULL, time_source "receipt";
                                             token and SOL amounts are provider floats (flag provider_float)
  helius_curve (bonding-curve account)       slot at "processed" commitment, exact u64 reserves; no wallet, no
                                             tx; event_time NULL (receipt time is within ~1 s of the slot)
  helius_migration_tx (getTransaction)       block time and slot, "confirmed": the best timestamps we have
  dexscreener (scanner feature snapshots)    pool creation time as reported by DexScreener (time_source
                                             provider), detection = when the scanner first had market data
  wallet_trades (V1 tracker)                 block time (chain), detection time, commitment "confirmed"
"""

from __future__ import annotations

import base64
import struct
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from app.intel.early import EVENT_VERSION
from app.intel.features import key, utc

KINDS = ("TOKEN_CREATED", "POOL_CREATED", "FIRST_TRADE", "SWAP", "LIQUIDITY_ADDED", "LIQUIDITY_REMOVED",
         "BONDING_CURVE_PROGRESS", "TOKEN_GRADUATED", "WALLET_ENTRY", "WALLET_EXIT")

PUMP_DECIMALS = 6
LAMPORTS = Decimal(10) ** 9
REAL_TOKENS_START_RAW = 793_100_000 * 10 ** PUMP_DECIMALS
SKEW_TOLERANCE = timedelta(seconds=5)   # receipt later than ingestion by more than this: clocks disagree
DELAY_FLAG = timedelta(seconds=30)      # ingestion this long after receipt: a delayed or replayed delivery
PROGRESS_STEP = 10            # one BONDING_CURVE_PROGRESS event per 10 points crossed (ticks keep every change)


@dataclass
class Ev:
    kind: str
    chain: str
    token: str
    provider: str
    detected_at: datetime
    event_time: datetime | None = None
    time_source: str = "receipt"
    tx: str | None = None
    slot: int | None = None
    pool: str | None = None
    wallet: str | None = None
    commitment: str = "provider"
    confidence: float = 0.8
    data: dict[str, Any] = field(default_factory=dict)
    dedupe: str | None = None             # overrides the identity used for the event key

    def row(self, ingested_at: datetime) -> dict[str, Any]:
        ident = self.dedupe or f"{self.tx or ''}|{self.slot or ''}|{self.wallet or ''}"
        return {"event_key": key(EVENT_VERSION, self.chain, self.kind, self.provider, self.token, ident),
                "chain": self.chain, "kind": self.kind, "token_address": self.token, "pool_address": self.pool,
                "tx": self.tx, "slot": self.slot, "wallet": self.wallet, "event_time": self.event_time,
                "time_source": self.time_source, "detected_at": self.detected_at, "ingested_at": ingested_at,
                "available_at": max(self.detected_at, ingested_at) if ingested_at else self.detected_at,
                "provider": self.provider, "commitment": self.commitment, "confidence": self.confidence,
                "data": self.data or None}


@dataclass
class Tk:
    chain: str
    token: str
    kind: str                       # swap | curve_state
    ts: datetime
    time_source: str
    provider: str
    price_native: Decimal | None
    side: int = 0
    wallet: str | None = None
    tx: str | None = None
    slot: int | None = None
    token_raw: int | None = None
    quote_raw: int | None = None
    liquidity_native_raw: int | None = None
    pool: str | None = None
    flags: list[str] = field(default_factory=list)
    chain_time: datetime | None = None       # block time, when the source gives one
    provider_time: datetime | None = None    # the provider's own timestamp, when it gives one
    received_at: datetime | None = None      # Sirb's receipt; None for a historical backfill
    backfill: bool = False                   # fetched later for a past period: available only from ingestion

    def times(self, ingested_at: datetime | None) -> tuple[dict[str, Any], list[str]]:
        """Distinct, UTC timestamps and the availability rule. Never invents a missing time."""
        flags: list[str] = []
        rec = None if self.backfill else (self.received_at or (self.ts if self.time_source == "receipt" else None))
        known = [t for t in (rec, ingested_at) if t is not None]
        avail = max(known) if known else None
        if self.backfill:
            flags.append("backfill")
            avail = ingested_at                 # never before Sirb actually had it
        if ingested_at is not None and rec is not None and rec - ingested_at > SKEW_TOLERANCE:
            flags.append("clock_skew")           # scanner clock ahead of the worker: keep the later time
        if ingested_at is not None and rec is not None and ingested_at - rec > DELAY_FLAG:
            flags.append("delayed")
        return {"chain_time": self.chain_time, "provider_time": self.provider_time, "received_at": rec,
                "ingested_at": ingested_at, "available_at": avail}, flags

    def row(self, sol_usd: Decimal | None, ingested_at: datetime | None = None) -> dict[str, Any]:
        usd = self.price_native * sol_usd if (self.price_native is not None and sol_usd) else None
        times, tflags = self.times(ingested_at)
        return {**times, "tick_key": key(EVENT_VERSION, self.chain, self.token, self.kind, self.provider, self.tx or "",
                                str(self.slot or ""), self.ts.isoformat(), str(self.side), self.wallet or ""),
                "chain": self.chain, "token_address": self.token, "pool_address": self.pool, "kind": self.kind,
                "ts": self.ts, "time_source": self.time_source, "slot": self.slot, "tx": self.tx, "side": self.side,
                "wallet": self.wallet, "token_raw": None if self.token_raw is None else Decimal(self.token_raw),
                "token_decimals": PUMP_DECIMALS,
                "quote_raw": None if self.quote_raw is None else Decimal(self.quote_raw),
                "price_native": self.price_native, "price_usd": usd,
                "usd_source": "sol_series" if usd is not None else None,
                "liquidity_native_raw": None if self.liquidity_native_raw is None else
                Decimal(self.liquidity_native_raw), "provider": self.provider,
                "flags": (self.flags + tflags + ([] if usd is not None or self.price_native is None
                                                 else ["usd_unavailable"])) or None}


def _wall(item: dict[str, Any]) -> datetime:
    return datetime.fromtimestamp(float(item["wall"]), tz=timezone.utc)


def _raw(v: Any, decimals: int) -> int | None:
    """A provider float amount -> integer base units (approximate: the provider already rounded it)."""
    try:
        d = Decimal(str(v))
    except Exception:
        return None
    if not d.is_finite() or d < 0:
        return None
    return int((d * (Decimal(10) ** decimals)).to_integral_value())


def parse_curve_raw(data_b64: str) -> dict[str, Any] | None:
    """pump.fun bonding-curve account -> exact integer reserves (8-byte discriminator, five u64, bool)."""
    try:
        raw = base64.b64decode(data_b64)
        v_tok, v_sol, r_tok, r_sol, supply = struct.unpack_from("<QQQQQ", raw, 8)
        complete = bool(raw[48]) if len(raw) > 48 else False
    except Exception:
        return None
    if v_tok <= 0:
        return None
    price = (Decimal(v_sol) / LAMPORTS) / (Decimal(v_tok) / Decimal(10) ** PUMP_DECIMALS)
    progress = max(0.0, min(100.0, (1 - r_tok / REAL_TOKENS_START_RAW) * 100)) if not complete else 100.0
    return {"v_tok": v_tok, "v_sol": v_sol, "r_tok": r_tok, "r_sol": r_sol, "supply": supply,
            "complete": complete, "price_native": price, "progress": round(progress, 3)}


def from_pumpportal(item: dict[str, Any]) -> tuple[list[Ev], list[Tk]]:
    msg = (item.get("data") or {}).get("msg") or {}
    tx_type = msg.get("txType")
    mint = str(msg.get("mint") or "")
    if not mint:
        return [], []
    det = _wall(item)
    sig = str(msg.get("signature") or "") or None
    src = item.get("source") or "pumpportal"
    flags = ["provider_float", "time_is_receipt"]
    if tx_type == "create":
        dev = msg.get("traderPublicKey")
        ev = [Ev("TOKEN_CREATED", "solana", mint, src, det, tx=sig, wallet=dev, confidence=0.85,
                 data={"symbol": str(msg.get("symbol") or "")[:32], "name": str(msg.get("name") or "")[:64],
                       "bonding_curve": msg.get("bondingCurveKey"), "initial_buy_tokens": msg.get("initialBuy"),
                       "initial_buy_sol": msg.get("solAmount"), "market_cap_sol": msg.get("marketCapSol"),
                       "platform": "pump_fun", "flags": flags}),
              Ev("LIQUIDITY_ADDED", "solana", mint, src, det, tx=sig, pool=msg.get("bondingCurveKey"),
                 confidence=0.8, data={"what": "bonding curve opened (virtual reserves)", "flags": flags})]
        if msg.get("initialBuy"):
            ev.append(Ev("FIRST_TRADE", "solana", mint, src, det, tx=sig, wallet=dev, confidence=0.8,
                         data={"side": "buy", "by": "creator", "sol": msg.get("solAmount"), "flags": flags},
                         dedupe="first_trade"))
        return ev, []
    if tx_type in ("buy", "sell"):
        side = 1 if tx_type == "buy" else -1
        tok_raw, sol_raw = _raw(msg.get("tokenAmount"), PUMP_DECIMALS), _raw(msg.get("solAmount"), 9)
        price = None
        if tok_raw and sol_raw:
            price = (Decimal(sol_raw) / LAMPORTS) / (Decimal(tok_raw) / Decimal(10) ** PUMP_DECIMALS)
        trader = msg.get("traderPublicKey")
        ev = [Ev("SWAP", "solana", mint, src, det, tx=sig, wallet=trader, confidence=0.8,
                 data={"side": tx_type, "sol": msg.get("solAmount"), "tokens": msg.get("tokenAmount"),
                       "v_sol": msg.get("vSolInBondingCurve"), "v_tokens": msg.get("vTokensInBondingCurve"),
                       "pool": msg.get("pool"), "flags": flags})]
        tk = [Tk("solana", mint, "swap", det, "receipt", src, price, side=side, wallet=trader, tx=sig,
                 token_raw=tok_raw, quote_raw=sol_raw, flags=list(flags))]
        return ev, tk
    if tx_type == "migrate":
        return [Ev("TOKEN_GRADUATED", "solana", mint, src, det, tx=sig, confidence=0.85,
                   data={"pool": msg.get("pool"), "flags": ["time_is_receipt"]}, dedupe="graduated")], []
    return [], []


def from_curve_account(item: dict[str, Any], last_progress: dict[str, float]) -> tuple[list[Ev], list[Tk]]:
    d = item.get("data") or {}
    mint, slot = str(d.get("mint") or ""), d.get("slot")
    st = parse_curve_raw(str(d.get("data") or ""))
    if not mint or st is None:
        return [], []
    det = _wall(item)
    src = item.get("source") or "helius_curve"
    ev: list[Ev] = []
    prev = last_progress.get(mint)
    if st["complete"]:
        ev.append(Ev("TOKEN_GRADUATED", "solana", mint, src, det, slot=slot, commitment="processed",
                     confidence=0.9, data={"via": "curve complete flag"}, dedupe="graduated"))
    else:
        if prev is None or int(st["progress"] // PROGRESS_STEP) > int(prev // PROGRESS_STEP):
            step = int(st["progress"] // PROGRESS_STEP) * PROGRESS_STEP
            ev.append(Ev("BONDING_CURVE_PROGRESS", "solana", mint, src, det, slot=slot, commitment="processed",
                         confidence=0.9, data={"progress": st["progress"], "step": step,
                                               "real_sol_lamports": st["r_sol"]}, dedupe=f"progress{step}"))
        last_progress[mint] = st["progress"]
    tk = [Tk("solana", mint, "curve_state", det, "receipt", src, st["price_native"], slot=slot,
             liquidity_native_raw=st["r_sol"], flags=["state_price", "processed"])]
    return ev, tk


def from_migration_tx(item: dict[str, Any]) -> tuple[list[Ev], list[Tk]]:
    d = item.get("data") or {}
    mint, sig = str(d.get("mint") or ""), d.get("signature")
    if not mint:
        return [], []
    det = _wall(item)
    bt = d.get("block_time")
    et = datetime.fromtimestamp(int(bt), tz=timezone.utc) if bt else None
    pool = (d.get("pool") or {}).get("pool") if isinstance(d.get("pool"), dict) else None
    common = dict(tx=sig, slot=d.get("slot"), event_time=et, time_source="chain" if et else "receipt",
                  commitment="confirmed", confidence=1.0 if et else 0.9)
    ev = [Ev("TOKEN_GRADUATED", "solana", mint, "helius_migration_tx", det, data={"pool": pool},
             dedupe="graduated_chain", **common)]
    if pool:
        ev += [Ev("POOL_CREATED", "solana", mint, "helius_migration_tx", det, pool=pool,
                  data={"dex": "pumpswap", "via": "migration"}, **common),
               Ev("LIQUIDITY_ADDED", "solana", mint, "helius_migration_tx", det, pool=pool,
                  data={"what": "migration liquidity (curve -> PumpSwap)", "migration": True}, **common)]
    return ev, []


def from_feature_snapshot(snap: Any) -> list[Ev]:
    """DexScreener pool creation, as first seen by the scanner (one event per token: the key ignores time)."""
    f = snap.features or {}
    age = f.get("token_age_minutes")
    obs = utc(snap.observed_at)
    created = obs - timedelta(minutes=float(age)) if age is not None else None
    return [Ev("POOL_CREATED", snap.chain, snap.token_address, "dexscreener", utc(snap.available_at),
               event_time=created, time_source="provider" if created else "receipt", commitment="provider",
               confidence=0.75, data={"dex_id": f.get("dex_id"), "liquidity_usd": f.get("liquidity_usd"),
                                      "snapshot_id": snap.id}, dedupe="first_seen")]


def from_wallet_trade(t: Any) -> list[Ev]:
    side = (t.side or "buy")
    kind = "WALLET_ENTRY" if side == "buy" else "WALLET_EXIT" if side == "sell" else None
    if kind is None:
        return []
    chain = str(getattr(t.chain, "value", t.chain))
    return [Ev(kind, chain, t.token_address, "wallet_trades", utc(t.detected_at), event_time=utc(t.block_time),
               time_source="chain" if t.block_time else "receipt", tx=t.tx_hash, wallet=t.wallet,
               commitment="confirmed", confidence=0.95,
               data={"usd": t.usd_value, "price_usd": t.price_usd, "liquidity_usd": t.liquidity_usd})]


def from_liquidity_drop(chain: str, token: str, prev: tuple[datetime, float], cur: tuple[datetime, float],
                        frac: float = 0.5) -> list[Ev]:
    """Inferred LIQUIDITY_REMOVED from two DexScreener liquidity readings (the provider's number, not a tx)."""
    if prev[1] and cur[1] is not None and prev[1] > 0 and cur[1] <= prev[1] * (1 - frac):
        return [Ev("LIQUIDITY_REMOVED", chain, token, "dexscreener", cur[0], commitment="provider", confidence=0.6,
                   data={"from_usd": prev[1], "to_usd": cur[1], "drop_pct": round((1 - cur[1] / prev[1]) * 100, 1),
                         "inferred": True, "between": [prev[0].isoformat(), cur[0].isoformat()]},
                   dedupe=f"liqdrop|{cur[0].isoformat()}")]
    return []
