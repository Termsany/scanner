"""Wallet trade reconstruction: transactions -> movements -> FIFO lots -> realized / unrealized PnL.

Accounting rules (docs/intelligence/SMART_MONEY_V2.md, "Trade reconstruction"):
  * token amounts are integer base units (int); USD amounts are Decimal. No float touches the ledger.
  * native SOL and wrapped SOL are one asset (NATIVE); SOL / USDC / USDT are quote assets that price a trade.
  * a buy is a tx the wallet signed in which it received exactly one non-quote token and paid quote value. A sell is
    the reverse. Fees (base + priority) of the tx are added to the cost of a buy and taken from the proceeds of a
    sell; fees of failed transactions are a separate cost.
  * tokens that arrive without a payment (transfer in, airdrop, a tx the wallet did not sign) get an UNKNOWN cost.
    Selling them never counts as profit: those proceeds go to `unknown_cost_proceeds_usd`, not to realized PnL.
  * tokens that leave without a payment are a transfer out: the lots leave the ledger at cost, nothing is realized.
  * a sale larger than the known balance (bought before the history we have) is unknown-cost for the excess.
  * token-for-token swaps and buys of several tokens at once have no USD price: the disposed side is an
    unknown-proceeds disposal and the received side has an unknown cost (flagged).
  * multi-hop routes net out inside the tx (only net balance changes are used), so intermediate tokens never
    appear. Rent deposits for new token accounts are part of the native balance change and are flagged.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Iterable

NATIVE = "SOL"
WSOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
STABLES = {USDC: 6, USDT: 6}
LAMPORTS = 10 ** 9
BASE_FEE_LAMPORTS = 5000          # per signature; anything above it in meta.fee is the priority fee
DUST_FRACTION = Decimal("0.005")  # a position below 0.5 % of its peak counts as closed
ZERO = Decimal(0)


def units(raw: int, decimals: int) -> Decimal:
    return Decimal(raw) / (Decimal(10) ** decimals)


@dataclass(frozen=True)
class Leg:
    """Net balance change of the wallet for one asset in one transaction (+ received, - sent)."""

    token: str
    raw: int
    decimals: int
    counterparty: str | None = None
    tax_raw: int = 0                # observable transfer tax on this leg (EVM fee-on-transfer), else 0


@dataclass
class WalletTx:
    chain: str
    wallet: str
    tx_hash: str
    block_time: datetime | None
    detected_at: datetime
    success: bool = True
    signed: bool = True
    fee_raw: int = 0                 # native base units the wallet paid (0 if someone else paid)
    priority_fee_raw: int = 0
    native_raw: int = 0              # native balance change EXCLUDING the fee
    legs: list[Leg] = field(default_factory=list)
    native_usd: Decimal | None = None   # USD per whole native unit at the time (None = unknown)
    native_counterparty: str | None = None
    source: str = "solana_rpc"
    flags: list[str] = field(default_factory=list)


@dataclass
class Movement:
    kind: str                         # buy sell transfer_in transfer_out airdrop native_in native_out failed
    chain: str
    wallet: str
    tx_hash: str
    leg: int
    time: datetime
    detected_at: datetime
    token: str | None = None
    raw: int = 0
    decimals: int = 0
    quote_usd: Decimal | None = None  # paid (buy) / received (sell) in USD, before fees
    quote_native: int | None = None   # paid / received in native base units (lamports) when SOL was the quote
    fee_usd: Decimal | None = None
    fee_raw: int = 0
    priority_fee_raw: int = 0
    counterparty: str | None = None
    signed: bool = True
    success: bool = True
    flags: list[str] = field(default_factory=list)
    source: str = "solana_rpc"

    @property
    def price_usd(self) -> Decimal | None:
        if self.quote_usd is None or self.raw <= 0:
            return None
        return self.quote_usd / units(self.raw, self.decimals)


def _quote_usd(leg: Leg, native_usd: Decimal | None) -> Decimal | None:
    if leg.token in STABLES:
        return units(leg.raw, leg.decimals)
    if leg.token in (WSOL, NATIVE):
        return None if native_usd is None else units(leg.raw, leg.decimals) * native_usd
    return None


def classify(tx: WalletTx) -> list[Movement]:
    """Turn one transaction into wallet movements (see the module rules)."""
    t = tx.block_time or tx.detected_at
    fee_usd = (units(tx.fee_raw, 9) * tx.native_usd) if tx.native_usd is not None else None
    base = dict(chain=tx.chain, wallet=tx.wallet, tx_hash=tx.tx_hash, time=t, detected_at=tx.detected_at,
                signed=tx.signed, success=tx.success, source=tx.source)
    if not tx.success:
        return [Movement(kind="failed", leg=0, fee_usd=fee_usd, fee_raw=tx.fee_raw,
                         priority_fee_raw=tx.priority_fee_raw, flags=list(tx.flags), **base)]
    # native SOL and wSOL are one asset
    legs: dict[str, Leg] = {}
    native = tx.native_raw
    for lg in tx.legs:
        if lg.raw == 0:
            continue
        if lg.token == WSOL:
            native += lg.raw
            continue
        prev = legs.get(lg.token)
        legs[lg.token] = lg if prev is None else Leg(lg.token, prev.raw + lg.raw, lg.decimals,
                                                     prev.counterparty or lg.counterparty, prev.tax_raw + lg.tax_raw)
    quote_legs = [lg for k, lg in legs.items() if k in STABLES]
    if native:
        quote_legs.append(Leg(NATIVE, native, 9, tx.native_counterparty))
    tokens = [lg for k, lg in legs.items() if k not in STABLES]
    flags = list(tx.flags)
    quote_val: Decimal | None = ZERO
    for q in quote_legs:
        v = _quote_usd(q, tx.native_usd)
        quote_val = None if (v is None or quote_val is None) else quote_val + v
    # SOL-quoted trades are exact in lamports even without a USD price
    q_native = native if quote_legs and all(q.token == NATIVE for q in quote_legs) else None
    ref = quote_val if quote_val is not None else q_native
    paid = ref is not None and ref < 0
    got = ref is not None and ref > 0
    ins = [lg for lg in tokens if lg.raw > 0]
    outs = [lg for lg in tokens if lg.raw < 0]
    out: list[Movement] = []
    n = 0

    def mv(kind: str, lg: Leg, quote: Decimal | None, fee: Decimal | None, fl: list[str],
           qn: int | None = None) -> Movement:
        nonlocal n
        n += 1
        return Movement(kind=kind, leg=n - 1, token=lg.token, raw=abs(lg.raw), decimals=lg.decimals,
                        quote_usd=quote, quote_native=qn, fee_usd=fee, counterparty=lg.counterparty, flags=fl,
                        **base)

    fee_share = None
    trades = len(ins) + len(outs)
    if fee_usd is not None and trades:
        fee_share = fee_usd / trades
    if native and quote_val is None:
        flags.append("native_price_unknown")
    if tx.signed and len(ins) == 1 and not outs and paid:
        fl = flags + (["rent_in_native_delta"] if native < 0 else [])
        out.append(mv("buy", ins[0], None if quote_val is None else -quote_val, fee_share, fl,
                      None if q_native is None else -q_native))
    elif tx.signed and len(outs) == 1 and not ins and got:
        out.append(mv("sell", outs[0], quote_val, fee_share, flags, q_native))
    elif tx.signed and ins and outs:
        # token-for-token: no USD price for either side
        for lg in outs:
            out.append(mv("sell", lg, None, fee_share, flags + ["token_to_token"]))
        for lg in ins:
            out.append(mv("buy", lg, None, fee_share, flags + ["token_to_token"]))
    elif tx.signed and len(ins) > 1 and paid:
        for lg in ins:
            out.append(mv("buy", lg, None, fee_share, flags + ["multi_token_buy"]))
    else:
        for lg in ins:
            kind = "transfer_in" if lg.counterparty and tx.signed else "airdrop" if not tx.signed else "transfer_in"
            out.append(mv(kind, lg, None, None, flags + (["unsigned"] if not tx.signed else [])))
        for lg in outs:
            out.append(mv("transfer_out", lg, None, fee_share, flags))
        if not tokens and native:
            k = "native_in" if native > 0 else "native_out"
            out.append(Movement(kind=k, leg=n, token=NATIVE, raw=abs(native), decimals=9,
                                quote_usd=None if quote_val is None else abs(quote_val), fee_usd=fee_usd,
                                counterparty=tx.native_counterparty, flags=flags, **base))
    for m in out:                         # the tx fee is split across its movements (never counted twice)
        m.fee_raw = tx.fee_raw // max(1, len(out))
        m.priority_fee_raw = tx.priority_fee_raw // max(1, len(out))
    for lg in tokens:
        if lg.tax_raw:
            for m in out:
                if m.token == lg.token:
                    m.flags.append(f"tax_raw:{lg.tax_raw}")
    return out


# ---- Solana jsonParsed transaction -> WalletTx ----------------------------------------------------------------------
def parse_solana_tx(tx: dict[str, Any], wallet: str, *, detected_at: datetime,
                    native_usd: Decimal | None) -> WalletTx | None:
    """getTransaction(jsonParsed, maxSupportedTransactionVersion=0) -> WalletTx with exact raw units."""
    if not tx:
        return None
    meta = tx.get("meta") or {}
    msg = (tx.get("transaction") or {}).get("message") or {}
    keys = msg.get("accountKeys") or []
    sigs = (tx.get("transaction") or {}).get("signatures") or []
    pk = [k.get("pubkey") if isinstance(k, dict) else k for k in keys]
    signers = [k.get("pubkey") for k in keys if isinstance(k, dict) and k.get("signer")]
    idx = pk.index(wallet) if wallet in pk else None
    payer = pk[0] if pk else None
    fee = int(meta.get("fee") or 0) if payer == wallet else 0
    prio = max(0, fee - BASE_FEE_LAMPORTS * max(1, len(sigs))) if fee else 0
    native = 0
    if idx is not None:
        pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
        if idx < len(pre) and idx < len(post):
            native = int(post[idx]) - int(pre[idx]) + fee
    bal: dict[str, list[int]] = {}
    dec: dict[str, int] = {}
    for side, entries in ((0, meta.get("preTokenBalances") or []), (1, meta.get("postTokenBalances") or [])):
        for e in entries:
            if e.get("owner") != wallet:
                continue
            ta = e.get("uiTokenAmount") or {}
            mint = e.get("mint")
            bal.setdefault(mint, [0, 0])[side] += int(ta.get("amount") or 0)
            dec[mint] = int(ta.get("decimals") or 0)
    # counterparty of a plain transfer: the other owner whose balance of the same mint moved the opposite way
    others: dict[str, str] = {}
    for e in (meta.get("postTokenBalances") or []):
        if e.get("owner") and e.get("owner") != wallet:
            others.setdefault(e.get("mint"), e.get("owner"))
    legs = [Leg(m, b[1] - b[0], dec.get(m, 0), others.get(m)) for m, b in bal.items() if b[1] != b[0]]
    native_cp = None
    if idx is not None and native and not legs:
        pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
        for j, k in enumerate(pk):
            if j != idx and j < len(pre) and j < len(post) and (int(post[j]) - int(pre[j])) * native < 0:
                native_cp = k
                break
    bt = tx.get("blockTime")
    return WalletTx(chain="solana", wallet=wallet, tx_hash=sigs[0] if sigs else str(tx.get("signature", "")),
                    block_time=datetime.fromtimestamp(bt, tz=timezone.utc) if bt else None,
                    detected_at=detected_at, success=meta.get("err") is None,
                    signed=(wallet in signers) if signers else True, fee_raw=fee, priority_fee_raw=prio,
                    native_raw=native, legs=legs, native_usd=native_usd, native_counterparty=native_cp)


def from_wallet_trade(row: Any) -> Movement | None:
    """Adapter for the V1 tracker's `wallet_trades` rows (float amounts priced at detection by DexScreener).

    Amounts are scaled to 9 synthetic decimals and flagged: these rows are approximations, never raw units."""
    side = (getattr(row, "side", None) or "buy")
    kind = getattr(row, "kind", None) or side
    if kind not in ("buy", "sell", "transfer"):
        return None
    amt = Decimal(str(row.amount or 0))
    if amt <= 0:
        return None
    raw = int((amt * LAMPORTS).to_integral_value())
    usd = Decimal(str(row.usd_value)) if row.usd_value is not None else None
    k = "transfer_out" if kind == "transfer" else kind
    chain = str(getattr(row.chain, "value", row.chain))
    detected = row.detected_at if row.detected_at.tzinfo else row.detected_at.replace(tzinfo=timezone.utc)
    bt = row.block_time
    if bt is not None and bt.tzinfo is None:
        bt = bt.replace(tzinfo=timezone.utc)
    return Movement(kind=k, chain=chain, wallet=row.wallet, tx_hash=row.tx_hash, leg=0, time=bt or detected,
                    detected_at=detected, token=row.token_address, raw=raw, decimals=9,
                    quote_usd=None if k == "transfer_out" else usd, fee_usd=None,
                    flags=["tracker_float_amount", "priced_at_detection"], source="wallet_trades")


# ---- ledger ---------------------------------------------------------------------------------------------------------
@dataclass
class Lot:
    raw: int
    cost_usd: Decimal | None          # None = cost unknown in USD
    cost_native: int | None           # lamports incl. the buy fee share; None = not bought with SOL
    time: datetime
    origin: str

    @property
    def unknown(self) -> bool:
        return self.cost_usd is None and self.cost_native is None

    def part(self, use: int) -> "Lot":
        return Lot(use, None if self.cost_usd is None else self.cost_usd * use / self.raw,
                   None if self.cost_native is None else self.cost_native * use // self.raw, self.time, self.origin)


@dataclass
class Campaign:
    """One position from flat to flat (or still open): what the wallet put in and took out of one token.

    PnL is kept in USD and, for SOL-quoted trades, exactly in lamports. A sold piece is "matched" in a unit when both
    its cost and its proceeds are known in that unit."""

    token: str
    chain: str
    wallet: str
    opened_at: datetime
    opened_detected_at: datetime
    closed_at: datetime | None = None
    closed_detected_at: datetime | None = None
    entries: int = 0
    exits: int = 0
    bought_raw: int = 0
    sold_raw: int = 0
    peak_raw: int = 0
    cost_usd: Decimal = ZERO                 # USD-priced buys incl. buy fees
    cost_native: int = 0                     # SOL-priced buys incl. buy fees, lamports
    proceeds_usd: Decimal = ZERO
    realized_pnl_usd: Decimal = ZERO
    matched_cost_usd: Decimal = ZERO
    proceeds_native: int = 0
    realized_pnl_native: int = 0
    matched_cost_native: int = 0
    usd_pieces: int = 0
    native_pieces: int = 0
    unmatched_pieces: int = 0                # sold units whose cost and proceeds share no known unit
    unknown_cost_proceeds_usd: Decimal = ZERO
    unknown_proceeds_raw: int = 0            # sold for an unknown price (token-for-token)
    transferred_in_raw: int = 0
    transferred_out_raw: int = 0
    fees_usd: Decimal = ZERO
    fees_native: int = 0
    first_buy_price: Decimal | None = None
    last_sell_price: Decimal | None = None
    entry_size_usd: Decimal | None = None
    flags: set[str] = field(default_factory=set)

    @property
    def closed(self) -> bool:
        return self.closed_at is not None

    @property
    def known_cost(self) -> bool:
        """Every unit sold had a known cost and a known price in a common unit: the result is attributable."""
        return (self.unknown_cost_proceeds_usd == 0 and self.unknown_proceeds_raw == 0 and self.unmatched_pieces == 0
                and self.transferred_in_raw == 0 and (self.matched_cost_usd > 0 or self.matched_cost_native > 0))

    @property
    def unit(self) -> str | None:
        if self.matched_cost_native > 0 and self.usd_pieces <= self.native_pieces:
            return "native"
        if self.matched_cost_usd > 0:
            return "usd"
        return None

    @property
    def return_pct(self) -> float | None:
        if self.unit == "native":
            return float(Decimal(self.realized_pnl_native) / Decimal(self.matched_cost_native) * 100)
        if self.unit == "usd":
            return float(self.realized_pnl_usd / self.matched_cost_usd * 100)
        return None

    def pnl_usd(self, native_usd: Decimal | None = None) -> Decimal | None:
        """Realized PnL in USD: exact when USD-priced, else lamports x a SOL price (if given)."""
        if self.unit == "usd" and self.native_pieces == 0:
            return self.realized_pnl_usd
        if self.unit == "native" and native_usd is not None:
            return units(self.realized_pnl_native, 9) * native_usd
        return self.realized_pnl_usd if self.usd_pieces else None

    @property
    def hold_s(self) -> float | None:
        if self.closed_at is None:
            return None
        return (self.closed_at - self.opened_at).total_seconds()


@dataclass
class Ledger:
    lots: dict[str, deque[Lot]] = field(default_factory=dict)
    decimals: dict[str, int] = field(default_factory=dict)
    open: dict[str, Campaign] = field(default_factory=dict)
    campaigns: list[Campaign] = field(default_factory=list)
    failed_fees_usd: Decimal = ZERO
    failed_fees_native: int = 0
    failed_count: int = 0
    native_in_raw: int = 0
    native_out_raw: int = 0
    unknown_fee_count: int = 0

    def held(self, token: str) -> int:
        return sum(lot.raw for lot in self.lots.get(token, ()))

    def _campaign(self, m: Movement) -> Campaign:
        c = self.open.get(m.token)
        if c is None:
            c = Campaign(token=m.token, chain=m.chain, wallet=m.wallet, opened_at=m.time,
                         opened_detected_at=m.detected_at)
            self.open[m.token] = c
            self.campaigns.append(c)
        return c

    def _take(self, token: str, raw: int) -> list[Lot]:
        """FIFO: remove `raw` units. Units beyond the balance come back as an unknown-cost piece."""
        q = self.lots.get(token) or deque()
        got: list[Lot] = []
        left = raw
        while left > 0 and q:
            lot = q[0]
            use = min(left, lot.raw)
            got.append(lot.part(use) if use < lot.raw else lot)
            left -= use
            if use == lot.raw:
                q.popleft()
            else:
                q[0] = lot.part(lot.raw - use)
        if left > 0:
            got.append(Lot(left, None, None, datetime.min.replace(tzinfo=timezone.utc), "before_history"))
        return got

    def _maybe_close(self, token: str, m: Movement) -> None:
        c = self.open.get(token)
        if c is None:
            return
        held = self.held(token)
        if held == 0 or (c.peak_raw and Decimal(held) <= Decimal(c.peak_raw) * DUST_FRACTION):
            c.closed_at, c.closed_detected_at = m.time, m.detected_at
            if held:
                c.flags.add("dust_left")
            del self.open[token]

    def apply(self, m: Movement) -> None:
        if m.kind == "failed":
            self.failed_count += 1
            self.failed_fees_native += m.fee_raw
            if m.fee_usd is None:
                self.unknown_fee_count += 1
            else:
                self.failed_fees_usd += m.fee_usd
            return
        if m.kind in ("native_in", "native_out"):
            if m.kind == "native_in":
                self.native_in_raw += m.raw
            else:
                self.native_out_raw += m.raw
            return
        tok = m.token or ""
        self.decimals[tok] = m.decimals
        fee_usd = m.fee_usd if m.fee_usd is not None else ZERO
        fee_nat = m.fee_raw if m.fee_raw else 0
        if m.fee_usd is None and m.kind in ("buy", "sell") and m.source != "wallet_trades":
            self.unknown_fee_count += 1
        if m.kind in ("buy", "transfer_in", "airdrop"):
            c = self._campaign(m)
            usd = (m.quote_usd + fee_usd) if (m.kind == "buy" and m.quote_usd is not None) else None
            nat = (m.quote_native + fee_nat) if (m.kind == "buy" and m.quote_native is not None) else None
            self.lots.setdefault(tok, deque()).append(Lot(m.raw, usd, nat, m.time, m.kind))
            if usd is not None or nat is not None:
                c.entries += 1
                c.bought_raw += m.raw
                c.cost_usd += usd if usd is not None else ZERO
                c.cost_native += nat or 0
                c.fees_usd += fee_usd
                c.fees_native += fee_nat
                if c.first_buy_price is None:
                    c.first_buy_price = m.price_usd
                if c.entry_size_usd is None and usd is not None:
                    c.entry_size_usd = usd
            else:
                c.transferred_in_raw += m.raw
                c.flags.update(m.flags)
                if m.kind == "buy":
                    c.entries += 1
            c.peak_raw = max(c.peak_raw, self.held(tok))
            return
        if m.kind in ("sell", "transfer_out"):
            c = self._campaign(m)
            pieces = self._take(tok, m.raw)
            c.fees_usd += fee_usd
            c.fees_native += fee_nat
            if m.kind == "transfer_out":
                c.transferred_out_raw += m.raw
                c.flags.add("transfer_out")
                self._maybe_close(tok, m)
                return
            c.exits += 1
            c.sold_raw += m.raw
            if m.quote_usd is None and m.quote_native is None:
                c.unknown_proceeds_raw += m.raw
                c.flags.update(m.flags)
                self._maybe_close(tok, m)
                return
            c.last_sell_price = m.price_usd
            net_usd = None if m.quote_usd is None else m.quote_usd - fee_usd
            net_nat = None if m.quote_native is None else m.quote_native - fee_nat
            for lot in pieces:
                if lot.unknown:
                    if net_usd is not None:
                        c.unknown_cost_proceeds_usd += net_usd * lot.raw / m.raw
                    else:
                        c.unmatched_pieces += 1
                    c.flags.add("unknown_cost_" + lot.origin)
                    continue
                if net_nat is not None and lot.cost_native is not None:
                    share = net_nat * lot.raw // m.raw
                    c.proceeds_native += share
                    c.matched_cost_native += lot.cost_native
                    c.realized_pnl_native += share - lot.cost_native
                    c.native_pieces += 1
                    if net_usd is not None and lot.cost_usd is not None:
                        share_u = net_usd * lot.raw / m.raw
                        c.proceeds_usd += share_u
                        c.matched_cost_usd += lot.cost_usd
                        c.realized_pnl_usd += share_u - lot.cost_usd
                elif net_usd is not None and lot.cost_usd is not None:
                    share_u = net_usd * lot.raw / m.raw
                    c.proceeds_usd += share_u
                    c.matched_cost_usd += lot.cost_usd
                    c.realized_pnl_usd += share_u - lot.cost_usd
                    c.usd_pieces += 1
                else:
                    c.unmatched_pieces += 1
                    c.flags.add("mixed_units")
            self._maybe_close(tok, m)

    def apply_all(self, moves: Iterable[Movement]) -> "Ledger":
        for m in sorted(moves, key=lambda x: (x.time, x.tx_hash, x.leg)):
            self.apply(m)
        return self

    def unrealized(self, prices_usd: dict[str, Decimal]) -> dict[str, Any]:
        """Mark open lots to market. Lots with no USD cost get a value but no PnL."""
        pnl = ZERO
        value_known = ZERO
        value_unknown = ZERO
        unpriced = []
        for tok, q in self.lots.items():
            held = [lot for lot in q if lot.raw > 0]
            if not held:
                continue
            px = prices_usd.get(tok)
            if px is None:
                unpriced.append(tok)
                continue
            d = self.decimals.get(tok, 0)
            for lot in held:
                v = units(lot.raw, d) * px
                if lot.cost_usd is None:
                    value_unknown += v
                else:
                    value_known += v
                    pnl += v - lot.cost_usd
        return {"unrealized_pnl_usd": pnl, "open_value_known_cost_usd": value_known,
                "open_value_unknown_cost_usd": value_unknown, "unpriced_tokens": sorted(unpriced)}

    def summary(self) -> dict[str, Any]:
        closed = [c for c in self.campaigns if c.closed]
        known = [c for c in closed if c.known_cost]
        return {
            "realized_pnl_usd": sum((c.realized_pnl_usd for c in self.campaigns), ZERO),
            "realized_pnl_native_lamports": sum(c.realized_pnl_native for c in self.campaigns),
            "realized_pnl_known_closed_usd": sum((c.realized_pnl_usd for c in known), ZERO),
            "trading_cash_in_usd": sum((c.cost_usd for c in self.campaigns), ZERO),
            "trading_cash_out_usd": sum((c.proceeds_usd + c.unknown_cost_proceeds_usd for c in self.campaigns), ZERO),
            "trading_cash_in_native_lamports": sum(c.cost_native for c in self.campaigns),
            "trading_cash_out_native_lamports": sum(c.proceeds_native for c in self.campaigns),
            "unknown_cost_proceeds_usd": sum((c.unknown_cost_proceeds_usd for c in self.campaigns), ZERO),
            "external_in_native_lamports": self.native_in_raw, "external_out_native_lamports": self.native_out_raw,
            "transfers_in_positions": sum(1 for c in self.campaigns if c.transferred_in_raw),
            "transfers_out_positions": sum(1 for c in self.campaigns if c.transferred_out_raw),
            "failed_tx": self.failed_count, "failed_tx_fees_usd": self.failed_fees_usd,
            "failed_tx_fees_lamports": self.failed_fees_native, "fees_unknown_usd": self.unknown_fee_count,
            "campaigns": len(self.campaigns), "closed": len(closed), "closed_known_cost": len(known),
            "open": len(self.open),
        }


def movement_rows(moves: Iterable[Movement]) -> list[dict[str, Any]]:
    """Rows for intel_sm_wallet_txs."""
    from app.intel.features import key

    rows = []
    for m in moves:
        rows.append({
            "tx_key": key(m.chain, m.tx_hash, m.wallet, m.token or "", m.leg, m.kind), "chain": m.chain,
            "wallet": m.wallet, "tx_hash": m.tx_hash, "leg": m.leg, "kind": m.kind, "token_address": m.token,
            "raw_amount": Decimal(m.raw), "decimals": m.decimals, "quote_usd": m.quote_usd,
            "quote_native_raw": None if m.quote_native is None else Decimal(abs(m.quote_native)),
            "fee_raw": Decimal(m.fee_raw), "priority_fee_raw": Decimal(m.priority_fee_raw), "fee_usd": m.fee_usd,
            "counterparty": m.counterparty, "success": m.success, "signed": m.signed, "flags": sorted(set(m.flags)),
            "block_time": m.time, "detected_at": m.detected_at, "source": m.source})
    return rows


def movement_from_row(r: Any) -> Movement:
    def aware(t):
        return t if t is None or t.tzinfo else t.replace(tzinfo=timezone.utc)

    return Movement(kind=r.kind, chain=r.chain, wallet=r.wallet, tx_hash=r.tx_hash, leg=r.leg,
                    time=aware(r.block_time) or aware(r.detected_at), detected_at=aware(r.detected_at),
                    token=r.token_address, raw=int(r.raw_amount or 0), decimals=r.decimals or 0,
                    quote_usd=r.quote_usd, fee_usd=r.fee_usd, fee_raw=int(r.fee_raw or 0),
                    quote_native=None if r.quote_native_raw is None else int(r.quote_native_raw),
                    priority_fee_raw=int(r.priority_fee_raw or 0), counterparty=r.counterparty, signed=r.signed,
                    success=r.success, flags=list(r.flags or []), source=r.source)
