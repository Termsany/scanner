"""Copy-trading accounts stored in the database (table trading_accounts), edited from the /accounts page.

On first use the table is seeded from the environment (LIVE_* settings and LIVE_ACCOUNTS), so existing accounts keep
running unchanged and keep their keys in the environment. Accounts made on the page get a new wallet (or an imported
key) stored encrypted with LIVE_KEY_ENCRYPTION_KEY; the key is never sent back, except once when generated.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.live import PUBKEY, Account, Leader, _get, _key, accounts_from_settings, load_keypair
from app.models import Chain, SmartWallet, TradingAccount, WalletSource

NAME_RE = re.compile(r"[a-z0-9_]{1,24}")
WALLET_RE = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")
MAX_LEADERS = 25


class AccountError(ValueError):
    pass


# ---- private keys -------------------------------------------------------------
# Stored secrets (wallet keys, two-step secrets) are Fernet tokens. Key "v1" is LIVE_KEY_ENCRYPTION_KEY and its
# tokens are stored bare (the format every existing row already has, so a rollback can still read them). Any other
# key id writes "k:<id>:<token>", so each row says which key opens it and keys can be rotated one by one.
KEY_PREFIX = "k:"
LEGACY_KEY_ID = "v1"


def encryption_keys(s: Settings) -> dict[str, str]:
    keys = {k: v for k, v in (s.live_key_encryption_keys or {}).items() if v}
    if s.live_key_encryption_key:
        keys[LEGACY_KEY_ID] = s.live_key_encryption_key
    return keys


def _fernet(s: Settings, key_id: str | None = None):
    from cryptography.fernet import Fernet

    key_id = key_id or s.live_key_encryption_key_id or LEGACY_KEY_ID
    key = encryption_keys(s).get(key_id)
    if not key:
        if key_id == LEGACY_KEY_ID:
            raise AccountError("LIVE_KEY_ENCRYPTION_KEY is not set on the server")
        raise AccountError(f"encryption key {key_id!r} is not configured (LIVE_KEY_ENCRYPTION_KEYS)")
    try:
        return Fernet(key.encode())
    except Exception:
        raise AccountError(f"encryption key {key_id!r} is not a valid Fernet key") from None


def key_id_of(token: str) -> str:
    """Which key a stored secret was written with."""
    if token.startswith(KEY_PREFIX):
        parts = token.split(":", 2)
        if len(parts) == 3 and parts[1]:
            return parts[1]
        raise AccountError("malformed encrypted secret")
    return LEGACY_KEY_ID


def encrypt_key(s: Settings, secret: str, key_id: str | None = None) -> str:
    key_id = key_id or s.live_key_encryption_key_id or LEGACY_KEY_ID
    token = _fernet(s, key_id).encrypt(secret.encode()).decode()
    return token if key_id == LEGACY_KEY_ID else f"{KEY_PREFIX}{key_id}:{token}"


def decrypt_key(s: Settings, token: str) -> str:
    key_id = key_id_of(token)
    raw = token.split(":", 2)[2] if token.startswith(KEY_PREFIX) else token
    return _fernet(s, key_id).decrypt(raw.encode()).decode()


def reencrypt(s: Settings, token: str, key_id: str | None = None) -> str | None:
    """`token` under the current (or given) key, checked by decrypting it back; None when it already is."""
    target = key_id or s.live_key_encryption_key_id or LEGACY_KEY_ID
    if key_id_of(token) == target:
        return None
    secret = decrypt_key(s, token)
    new = encrypt_key(s, secret, target)
    if decrypt_key(s, new) != secret:                 # never write something we can't read back
        raise AccountError("re-encryption check failed")
    return new


def new_wallet() -> tuple[str, str]:
    """(pubkey, base58 secret) of a fresh Solana keypair; the secret imports into Phantom as a private key."""
    from solders.keypair import Keypair

    kp = Keypair()
    return str(kp.pubkey()), str(kp)


def private_key_for(row: TradingAccount, s: Settings) -> str | None:
    if row.key_source == "db":
        return decrypt_key(s, row.key_enc) if row.key_enc else None
    for a in accounts_from_settings(s):
        if a.name == row.name:
            return a.private_key
    return None


# ---- rows <-> engine accounts ----------------------------------------------------
def clean_leaders(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out, seen = [], set()
    for d in raw or []:
        w = str(d.get("wallet", "")).strip()
        if not WALLET_RE.fullmatch(w):
            raise AccountError(f"not a Solana wallet address: {w[:50]!r}")
        if w in seen:
            continue
        seen.add(w)
        size = d.get("size_usd")
        if size is not None:
            size = float(size)
            if not 0 < size <= 100_000:
                raise AccountError(f"entry size for {w[:6]} must be above $0")
        chase = d.get("max_chase_pct")
        if chase is not None and chase != "":
            chase = float(chase)
            if not 0 <= chase <= 10_000:
                raise AccountError(f"max chase for {w[:6]} must be between 0% and 10000%")
        else:
            chase = None
        def num(key: str, lo: float, hi: float, what: str) -> float | None:
            v = d.get(key)
            if v is None or v == "":
                return None
            v = float(v)
            if not lo <= v <= hi:
                raise AccountError(f"{what} for {w[:6]} must be between {lo:g} and {hi:g}")
            return v

        q_tp = num("quick_tp_pct", 1, 10_000, "quick exit take profit %")
        if isinstance(d.get("quick_sl_pct"), (int, float)) and d["quick_sl_pct"] > 0:
            d = {**d, "quick_sl_pct": -d["quick_sl_pct"]}     # "15" on the page means a 15% stop loss
        q_sl = num("quick_sl_pct", -99, -1, "quick exit stop loss %")
        q_h = num("quick_hours", 0.05, 24 * 30, "quick exit time limit (hours)")
        # the wallet's own exit rules (2026-11-26): each one on its own, the first one reached sells
        tc_x = num("take_capital_x", 1.1, 100, "take-capital multiple")
        fx = num("full_exit_x", 1.05, 1000, "sell-all multiple")
        if isinstance(d.get("stop_pct"), (int, float)) and d["stop_pct"] > 0:
            d = {**d, "stop_pct": -d["stop_pct"]}             # "35" on the page means a 35% stop loss
        sl = num("stop_pct", -99, -1, "stop loss %")
        trail = num("trail_pct", 1, 95, "trailing stop %")
        hours = num("max_hours", 0.05, 24 * 90, "time limit (hours)")
        stop = d.get("stop")
        one = d.get("one_buy_day")
        out.append({"wallet": w, "label": str(d.get("label") or "")[:40],
                    "unconditional": bool(d.get("unconditional")), "new_tokens_only": bool(d.get("new_tokens_only")),
                    "size_usd": size, "enabled": d.get("enabled") is not False, "max_chase_pct": chase,
                    "quick_exit": bool(d.get("quick_exit")), "ignore_sells": bool(d.get("ignore_sells")),
                    "quick_tp_pct": q_tp, "quick_sl_pct": q_sl, "quick_hours": q_h, "mirror": bool(d.get("mirror")),
                    "take_capital": d.get("take_capital") is not False, "take_capital_x": tc_x, "full_exit_x": fx,
                    "stop": None if stop is None else bool(stop), "stop_pct": sl, "trail_pct": trail,
                    "max_hours": hours, "one_buy_day": None if one is None else bool(one)})
    if len(out) > MAX_LEADERS:
        raise AccountError(f"at most {MAX_LEADERS} smart wallets per account")
    return out


def check_limits(size: float, max_open: float, max_loss: float, take_capital: float | None,
                 max_hold: int | None) -> None:
    from app.risk import finite

    # NaN compares False with everything: without this, NaN passed every check below and then disabled the
    # engine's budget and daily-loss checks (and the admin caps) for good
    for v in (size, max_open, max_loss) + ((take_capital,) if take_capital is not None else ()) + (
            (max_hold,) if max_hold is not None else ()):
        if not finite(v):
            raise AccountError("limits must be plain numbers")
    if not 0 < size <= 100_000:
        raise AccountError("entry size must be above $0")
    if not size <= max_open <= 10_000_000:
        raise AccountError("trading budget (max open) must be at least one entry")
    if not 0 < max_loss <= 10_000_000:
        raise AccountError("max daily loss must be above $0")
    if take_capital is not None and not 10 <= take_capital <= 10_000:
        raise AccountError("take-capital target must be between 10% and 10000%")
    if max_hold is not None and not 1 <= max_hold <= 24 * 90:
        raise AccountError("max hold must be between 1 and 2160 hours")


def to_account(row: TradingAccount, s: Settings, private_key: str | None) -> Account:
    leaders = {d["wallet"]: Leader(d["wallet"], d.get("label") or "", bool(d.get("unconditional")),
                                   bool(d.get("new_tokens_only")), d.get("size_usd"), d.get("enabled") is not False,
                                   d.get("max_chase_pct"), bool(d.get("quick_exit")), bool(d.get("ignore_sells")),
                                   d.get("quick_tp_pct"), d.get("quick_sl_pct"), d.get("quick_hours"),
                                   mirror=bool(d.get("mirror")), take_capital=d.get("take_capital") is not False,
                                   take_capital_x=d.get("take_capital_x"), full_exit_x=d.get("full_exit_x"),
                                   stop=d.get("stop"), stop_pct=d.get("stop_pct"), trail_pct=d.get("trail_pct"),
                                   max_hours=d.get("max_hours"), one_buy_day=d.get("one_buy_day"))
               for d in row.leaders or []}
    return Account(row.name, row.size_usd, row.max_open_usd, row.max_daily_loss_usd, list(leaders), private_key,
                   leaders=leaders, paused=bool(row.paused or row.billing_hold), take_capital_at_pct=row.take_capital_at_pct,
                   max_hold_hours=row.max_hold_hours,
                   curve_bots={k: v for k, v in bots_of(row).items() if v.get("enabled")},
                   dry=bool(getattr(row, "dry_run", False)))


def bots_of(row: TradingAccount) -> dict[str, dict[str, Any]]:
    """The account's curve bots, {rule: {"enabled", "size_usd"}}; before they were set up on /live, the single
    curve_strategy is the one bot (on, at the account's entry size)."""
    bots = getattr(row, "curve_bots", None)
    if bots is not None:
        return {k: {"enabled": bool(v.get("enabled")), "size_usd": v.get("size_usd"),
                    "exit_at": v.get("exit_at"), "tp_pct": v.get("tp_pct")} for k, v in bots.items()}
    cs = getattr(row, "curve_strategy", None)
    return {cs: {"enabled": True, "size_usd": None, "exit_at": None, "tp_pct": None}} if cs else {}


async def seed(session: AsyncSession, s: Settings) -> None:
    """First run: copy the environment's accounts into the table (keys stay in the environment)."""
    if (await session.execute(select(func.count(TradingAccount.id)))).scalar():
        return
    for a in accounts_from_settings(s):
        session.add(TradingAccount(
            name=a.name, key_source="env", pubkey=await _get(session, _key(PUBKEY, a.name)),
            size_usd=a.size_usd, max_open_usd=a.max_open_usd, max_daily_loss_usd=a.max_daily_loss_usd,
            take_capital_at_pct=s.live_take_capital_at_pct,
            leaders=[{"wallet": w, "label": "", "unconditional": w in s.live_unconditional_wallets,
                      "new_tokens_only": w in s.live_new_tokens_only_wallets, "size_usd": None}
                     for w in a.wallets],
        ))
    await session.commit()


async def rows(session: AsyncSession, s: Settings) -> list[TradingAccount]:
    await seed(session, s)
    return list((await session.execute(select(TradingAccount).order_by(TradingAccount.id))).scalars().all())


async def load_accounts(session: AsyncSession, s: Settings) -> list[Account]:
    """Enabled accounts, ready for the engine (with their private keys and the owner's Telegram chat)."""
    from app.models import User

    linked = (await session.execute(
        select(User).where(User.tg_chat_id.is_not(None), User.status == "active"))).scalars().all()
    chats = {u.id: u.tg_chat_id for u in linked}
    langs = {u.id: ("en" if u.lang == "en" else "ar") for u in linked}
    out = []
    for r in await rows(session, s):
        if r.enabled:
            try:
                # a dry-run account never gets its key: nothing it does can be signed
                key = None if getattr(r, "dry_run", False) else private_key_for(r, s)
            except Exception:
                key = None                     # wrong encryption key: account stays idle, the worker says why
            a = to_account(r, s, key)
            a.user_chat_id = chats.get(r.user_id) if r.user_id else None
            a.user_lang = langs.get(r.user_id, "ar") if r.user_id else "ar"
            out.append(a)
    return out


async def ensure_tracked(session: AsyncSession, wallets: list[str]) -> None:
    """The copy engine acts on the tracker's trades: every leader must be on its watchlist."""
    for w in wallets:
        sw = (await session.execute(select(SmartWallet).where(
            SmartWallet.chain == Chain.solana, SmartWallet.address == w))).scalars().first()
        if sw is None:
            session.add(SmartWallet(chain=Chain.solana, address=w, label="copied", source=WalletSource.manual,
                                    enabled=False, track_buys=True))
        elif not sw.track_buys:
            sw.track_buys = True


def curve_choice(value: str | None) -> str | None:
    """A curve rule an account may trade for real (app/curve_live.py), or None. "" / "none" clears it."""
    from app.curve_live import live_rules

    v = (value or "").strip()
    if v in ("", "none"):
        return None
    if v not in live_rules():
        raise AccountError(f"curve strategy must be one of: {', '.join(sorted(live_rules()))}")
    return v


def public(row: TradingAccount, open_positions: int = 0) -> dict[str, Any]:
    return {
        "name": row.name, "enabled": row.enabled, "paused": row.paused, "key_source": row.key_source,
        "pubkey": row.pubkey, "size_usd": row.size_usd, "max_open_usd": row.max_open_usd,
        "max_daily_loss_usd": row.max_daily_loss_usd, "take_capital_at_pct": row.take_capital_at_pct,
        "max_hold_hours": row.max_hold_hours, "leaders": row.leaders or [], "open_positions": open_positions,
        "user_id": row.user_id, "cap_size_usd": row.cap_size_usd, "cap_open_usd": row.cap_open_usd,
        "cap_loss_usd": row.cap_loss_usd, "key_revealed": bool(row.key_revealed),
        "billing_hold": bool(row.billing_hold), "curve_strategy": getattr(row, "curve_strategy", None),
        "curve_bots": bots_of(row), "dry_run": bool(getattr(row, "dry_run", False)),
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }
