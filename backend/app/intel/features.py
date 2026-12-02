"""Point-in-time features of one candidate (pure, no I/O).

Rules
-----
* Only what the scanner held at `observed_at` goes in. Nothing is fetched or recomputed later.
* Unknown stays unknown: a value the provider did not give is None and its name is listed in `missing`.
* A value older than its freshness limit is kept but listed in `stale` (provenance says how old).
* `available_at` = max(observed_at, every input's fetch time): a security report fetched after the observation
  (possible only in reconstructed history) pushes availability later instead of leaking backwards.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from app.intel import FEATURE_SCHEMA_VERSION

SECURITY_STALE_SECONDS = 2 * 3600     # security reports are cached 30 min; older than 2h is stale
MARKET_STALE_SECONDS = 10 * 60

MARKET_FIELDS = (
    "price_usd", "liquidity_usd", "market_cap", "fdv", "volume_m5", "volume_h1", "volume_h6", "volume_h24",
    "price_change_m5", "price_change_h1", "price_change_h6", "price_change_h24",
    "buys_m5", "sells_m5", "buys_h1", "sells_h1", "buys_h24", "sells_h24", "boosts_active",
)
SECURITY_FIELDS = (
    "is_honeypot", "is_mintable", "is_freezable", "cannot_sell_all", "owner_can_change_balance", "hidden_owner",
    "transfer_pausable", "lp_locked_pct", "top10_holders_pct", "holder_count", "creator_pct", "buy_tax",
    "sell_tax", "rugcheck_score",
)
FEATURE_NAMES = (
    *MARKET_FIELDS, "token_age_minutes", "n_discovery_sources", "dex_id", "quote_symbol", "curve_status",
    *SECURITY_FIELDS, "n_danger_risks", "security_providers",
    "smart_wallet_hits", "smart_inferred", "avg_trade_usd_h1",
    "vol_liq_h1", "buy_sell_ratio_h1", "mcap_liq", "hour_utc", "weekday_utc",
)


FIELD_GROUP: dict[str, str] = {
    **{f: "market" for f in MARKET_FIELDS}, "token_age_minutes": "market", "dex_id": "market", "quote_symbol": "market",
    "n_discovery_sources": "scanner", "curve_status": "derived",
    **{f: "security" for f in SECURITY_FIELDS}, "n_danger_risks": "security", "security_providers": "security",
    "smart_wallet_hits": "smart", "smart_inferred": "smart", "avg_trade_usd_h1": "derived",
    "vol_liq_h1": "derived", "buy_sell_ratio_h1": "derived", "mcap_liq": "derived", "hour_utc": "clock",
    "weekday_utc": "clock",
}


def compact_provenance(per_field: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Store provenance once per source group instead of once per field (~45 fields -> ~300 bytes).

    {"sources": {group: {provider, fetched_at}}, "status": {field: status != ok}, "overrides": {field: {...}}}"""
    sources: dict[str, dict[str, Any]] = {}
    status: dict[str, str] = {}
    overrides: dict[str, dict[str, Any]] = {}
    for name, p in per_field.items():
        g = FIELD_GROUP.get(name, "other")
        src = {"provider": p.get("provider"), "fetched_at": p.get("fetched_at")}
        if g not in sources:
            sources[g] = src
        elif sources[g] != src:
            overrides[name] = src
        if p.get("status", "ok") != "ok":
            status[name] = p["status"]
    out: dict[str, Any] = {"sources": sources, "status": status}
    if overrides:
        out["overrides"] = overrides
    return out


def field_provenance(prov: dict[str, Any], name: str) -> dict[str, Any]:
    """Expand one field's provenance from the compact form."""
    src = (prov.get("overrides") or {}).get(name) or (prov.get("sources") or {}).get(FIELD_GROUP.get(name, "other"), {})
    return {**src, "status": (prov.get("status") or {}).get(name, "ok")}


def utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _get(obj: Any, name: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def _ratio(a: Any, b: Any) -> float | None:
    try:
        if a is None or b is None or float(b) <= 0:
            return None
        return round(float(a) / float(b), 6)
    except (TypeError, ValueError):
        return None


def curve_status(dex_id: str | None, address: str) -> str:
    """pump.fun bonding curve vs graduated pool, from the DEX the primary pair trades on (no extra call)."""
    d = (dex_id or "").lower()
    if d in ("pumpfun", "pump.fun"):
        return "bonding"
    if d == "pumpswap" or (address.endswith("pump") and d in ("raydium", "meteora", "orca")):
        return "graduated"
    return "not_curve"


def canonical_hash(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()


def key(*parts: Any) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()


def build_features(
    m: Any, sec: Any, sm: Any, score: Any, observed_at: datetime,
) -> dict[str, Any]:
    """MarketMetrics + SecurityReport + SmartMoneyInfo + ScoreBreakdown -> one snapshot record (a plain dict).

    Every argument except `m` and `observed_at` may be None (not fetched); their fields are then missing.
    """
    observed_at = utc(observed_at)
    chain = str(getattr(_get(m, "chain"), "value", _get(m, "chain")))
    address = str(_get(m, "address"))
    feats: dict[str, Any] = {}
    prov: dict[str, Any] = {}
    missing: list[str] = []
    stale: list[str] = []
    obs_iso = observed_at.isoformat()

    def put(name: str, value: Any, provider: str, fetched_at: datetime | None, stale_after: float | None) -> None:
        if isinstance(value, float) and value != value:   # NaN is unknown, not a number
            value = None
        feats[name] = value
        status = "ok"
        if value is None:
            status = "missing"
            missing.append(name)
        elif fetched_at is not None and stale_after is not None and \
                (observed_at - fetched_at).total_seconds() > stale_after:
            status = "stale"
            stale.append(name)
        prov[name] = {"provider": provider, "fetched_at": fetched_at.isoformat() if fetched_at else None,
                      "status": status}

    for f in MARKET_FIELDS:
        put(f, _get(m, f), "dexscreener", observed_at, MARKET_STALE_SECONDS)
    created = utc(_get(m, "pair_created_at"))
    age = None
    if created is not None:
        age = round((observed_at - created).total_seconds() / 60.0, 2)
        if age < 0:          # a creation time in the future is a provider error, not a negative age
            age = None
    put("token_age_minutes", age, "dexscreener", observed_at, None)
    put("n_discovery_sources", len(_get(m, "discovery_sources") or []), "scanner", observed_at, None)
    put("dex_id", _get(m, "dex_id"), "dexscreener", observed_at, None)
    put("quote_symbol", _get(m, "quote_symbol"), "dexscreener", observed_at, None)
    put("curve_status", curve_status(_get(m, "dex_id"), address) if chain == "solana" else "not_curve",
        "derived", observed_at, None)

    sec_at = utc(_get(sec, "fetched_at")) if sec is not None else None
    sec_has = bool(sec is not None and _get(sec, "providers"))
    sec_provider = ",".join(_get(sec, "providers") or []) if sec_has else "none"
    for f in SECURITY_FIELDS:
        put(f, _get(sec, f) if sec_has else None, sec_provider, sec_at, SECURITY_STALE_SECONDS)
    risks = _get(sec, "risks") or [] if sec_has else None
    put("n_danger_risks", None if risks is None else sum(1 for r in risks if _get(r, "level") == "danger"),
        sec_provider, sec_at, SECURITY_STALE_SECONDS)
    put("security_providers", sec_provider if sec_has else None, sec_provider, sec_at, None)

    if sm is not None:
        put("smart_wallet_hits", len(_get(sm, "tracked_wallet_hits") or []), "smart_registry", observed_at, None)
        put("smart_inferred", bool(_get(sm, "inferred")), "smart_registry", observed_at, None)
        put("avg_trade_usd_h1", _get(sm, "avg_trade_usd_h1"), "derived", observed_at, None)
    else:
        for f in ("smart_wallet_hits", "smart_inferred", "avg_trade_usd_h1"):
            put(f, None, "smart_registry", None, None)

    put("vol_liq_h1", _ratio(_get(m, "volume_h1"), _get(m, "liquidity_usd")), "derived", observed_at, None)
    put("buy_sell_ratio_h1", _ratio(_get(m, "buys_h1"), _get(m, "sells_h1")), "derived", observed_at, None)
    mcap = _get(m, "market_cap") or _get(m, "fdv")
    put("mcap_liq", _ratio(mcap, _get(m, "liquidity_usd")), "derived", observed_at, None)
    put("hour_utc", observed_at.hour, "clock", observed_at, None)
    put("weekday_utc", observed_at.weekday(), "clock", observed_at, None)

    score_rec: dict[str, Any] = {"score_total": None, "score_version": None, "score_badge": None,
                                 "score_hard_fail": None, "score_components": None}
    if score is not None:
        comps: dict[str, Any] = {}
        for cat in ("security", "momentum", "smart_money"):
            c = _get(score, cat)
            comps[cat] = _get(c, "points")
            for comp in _get(c, "components") or []:
                comps[str(_get(comp, "key"))] = _get(comp, "points")
        comps["data_gaps"] = list(_get(score, "data_gaps") or [])
        badge = _get(score, "badge")
        score_rec = {"score_total": _get(score, "total"), "score_version": _get(score, "version"),
                     "score_badge": getattr(badge, "value", badge), "score_hard_fail": _get(score, "hard_fail"),
                     "score_components": comps}

    available_at = max(t for t in (observed_at, sec_at) if t is not None)
    body = {"features": feats, **score_rec}
    return {
        "snapshot_key": key(chain, address, obs_iso, FEATURE_SCHEMA_VERSION),
        "chain": chain, "token_address": address, "feature_schema_version": FEATURE_SCHEMA_VERSION,
        **score_rec, "features": feats, "provenance": compact_provenance(prov), "missing_fields": missing, "stale_fields": stale,
        "n_missing": len(missing), "content_hash": canonical_hash(body), "observed_at": observed_at,
        "available_at": available_at, "event_time": None,
    }
