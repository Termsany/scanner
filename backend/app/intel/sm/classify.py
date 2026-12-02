"""Evidence-based wallet classification (heuristic, versioned). A label is a hypothesis with a confidence level
and the facts behind it, never a proven identity. A wallet can carry several labels; `unknown` when nothing fits.

Labels: early_accumulator, momentum_trader, swing_trader, scalper, long_term_holder, market_maker, arbitrage_bot,
mev_sandwich, developer_associated, infrastructure, exchange, airdrop_farmer, coordinated, unknown.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, Sequence

from app.intel.sm import CLASSIFY_VERSION
from app.intel.sm.reconstruct import Movement

LEVELS = ("low", "medium", "high")


def _label(name: str, conf: str, **evidence: Any) -> dict[str, Any]:
    return {"label": name, "confidence": conf, "evidence": evidence, "version": CLASSIFY_VERSION}


def classify_wallet(m: dict[str, Any], moves: Sequence[Movement], *, infra: set[str] | None = None,
                    exchange: set[str] | None = None, dev_linked_tokens: int = 0, cluster_size: int = 1,
                    cluster_confidence: float | None = None, funded_wallets: int = 0) -> list[dict[str, Any]]:
    """m: wallet_metrics(); moves: the wallet's movements known by the same as_of."""
    out: list[dict[str, Any]] = []
    addr = moves[0].wallet if moves else None
    if addr and infra and addr in infra:
        out.append(_label("infrastructure", "high", reason="listed program / authority / router address"))
    if addr and exchange and addr in exchange:
        out.append(_label("exchange", "high", reason="listed exchange address"))
    trades = [x for x in moves if x.kind in ("buy", "sell") and x.success]
    if trades:
        span_d = max(1e-3, (max(x.time for x in trades) - min(x.time for x in trades)).total_seconds() / 86400)
        per_day = len(trades) / span_d
        # same token bought and sold in the same second / slot around other trades: sandwich or arbitrage
        by_tx_time: dict[tuple[str, int], set[str]] = defaultdict(set)
        for x in trades:
            by_tx_time[(x.token or "", int(x.time.timestamp()))].add(x.kind)
        same_sec_round = sum(1 for kinds in by_tx_time.values() if kinds == {"buy", "sell"})
        both = same_sec_round / max(1, len({x.token for x in trades}))
        tok_counts = Counter(x.token for x in trades)
        repeat = sum(1 for c in tok_counts.values() if c >= 20)
        if per_day > 300 or (same_sec_round >= 5 and both > 0.3):
            out.append(_label("mev_sandwich" if same_sec_round >= 5 else "arbitrage_bot",
                              "high" if per_day > 1000 or same_sec_round >= 20 else "medium",
                              trades_per_day=round(per_day, 1), same_second_round_trips=same_sec_round))
        elif per_day > 100 and repeat >= 3:
            out.append(_label("market_maker", "medium", trades_per_day=round(per_day, 1),
                              tokens_traded_20x=repeat))
        hold = m.get("median_hold_min")
        if hold is not None:
            if hold < 5:
                out.append(_label("scalper", "medium" if (m.get("closed_trades") or 0) >= 10 else "low",
                                  median_hold_min=hold))
            elif hold < 240:
                out.append(_label("momentum_trader", "low", median_hold_min=hold))
            elif hold < 7 * 1440:
                out.append(_label("swing_trader", "low", median_hold_min=hold))
            else:
                out.append(_label("long_term_holder", "low", median_hold_min=hold))
    acc = m.get("early_entry_accuracy")
    if (m.get("early_entries") or 0) >= 5 and acc is not None and acc >= 0.5:
        out.append(_label("early_accumulator", "medium" if m["early_entries"] >= 15 else "low",
                          early_entries=m["early_entries"], accuracy=acc))
    ins = [x for x in moves if x.kind in ("airdrop", "transfer_in")]
    if len(ins) >= 20 and len(ins) > 2 * len([x for x in moves if x.kind == "buy"]):
        out.append(_label("airdrop_farmer", "low", unpaid_receipts=len(ins)))
    if dev_linked_tokens:
        out.append(_label("developer_associated", "medium" if dev_linked_tokens >= 2 else "low",
                          tokens_with_deployer_funding=dev_linked_tokens))
    if funded_wallets >= 50:
        out.append(_label("infrastructure", "medium", reason="funds many wallets (distribution / exchange-like)",
                          funded_wallets=funded_wallets))
    if cluster_size >= 3 and (cluster_confidence or 0) >= 0.8:
        out.append(_label("coordinated", "medium", cluster_size=cluster_size, cluster_confidence=cluster_confidence))
    elif cluster_size >= 2:
        out.append(_label("coordinated", "low", cluster_size=cluster_size, cluster_confidence=cluster_confidence))
    return out or [_label("unknown", "low")]


def primary(labels: list[dict[str, Any]]) -> dict[str, Any]:
    return max(labels, key=lambda x: LEVELS.index(x["confidence"]))
