"""Microprice.

Simple (size-weighted) microprice, using the best quotes only:

    P_micro = (P_ask * Q_bid + P_bid * Q_ask) / (Q_bid + Q_ask)

A larger bid queue pulls the microprice toward the ask (buying pressure) and vice versa.

IMPORTANT identity: P_micro - P_mid = (spread / 2) * OBI_1. The simple microprice is
therefore a *rescaled top-of-book imbalance* and carries no information beyond OBI_1. The
pressure score treats them as ONE input to avoid double counting. The depth-weighted
variant below uses VWAPs of the top n levels and is not identical to OBI_n.

Limitations: ignores hidden liquidity and queue priority; Stoikov's martingale-adjusted
microprice (which needs a fitted Markov model) is out of scope here.
"""

from __future__ import annotations

from app.analytics.imbalance import Level


def microprice(bid_px: float, bid_qty: float, ask_px: float, ask_qty: float) -> float | None:
    total = bid_qty + ask_qty
    if total <= 0:
        return None
    return (ask_px * bid_qty + bid_px * ask_qty) / total


def microprice_deviation(
    bid_px: float, bid_qty: float, ask_px: float, ask_qty: float
) -> float | None:
    """P_micro - P_mid, in price units."""
    mp = microprice(bid_px, bid_qty, ask_px, ask_qty)
    return None if mp is None else mp - (bid_px + ask_px) / 2


def depth_weighted_microprice(bids: list[Level], asks: list[Level], n: int) -> float | None:
    """(VWAP_ask * V_bid + VWAP_bid * V_ask) / (V_bid + V_ask) over the top n levels."""
    b, a = bids[:n], asks[:n]
    vb, va = sum(q for _, q in b), sum(q for _, q in a)
    if vb <= 0 or va <= 0:
        return None
    vwap_b = sum(p * q for p, q in b) / vb
    vwap_a = sum(p * q for p, q in a) / va
    return (vwap_a * vb + vwap_b * va) / (vb + va)
