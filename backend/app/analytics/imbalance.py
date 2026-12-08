"""Order book imbalance (static, snapshot-based).

Definition (levels i = 1..n, best first, V = displayed quantity):

    OBI_n = (sum V_bid_i - sum V_ask_i) / (sum V_bid_i + sum V_ask_i)      in [-1, 1]

+1 means only bids are displayed, -1 only asks. Weighted variants multiply level i by
w_i = exp(-decay * (i - 1)) so nearer levels count more (decay = 0 is the plain OBI).

Input: bids/asks as lists of (price, qty), best first.  Update frequency: every book event.
Limitations: displayed liquidity is not executable liquidity (orders can be cancelled or
spoofed); OBI is a *state* measure, not flow (see order_flow.py for OFI). Returns None
when there is no displayed quantity.
"""

from __future__ import annotations

import math

Level = tuple[float, float]


def order_book_imbalance(bids: list[Level], asks: list[Level], n: int) -> float | None:
    return weighted_imbalance(bids, asks, n, decay=0.0)


def weighted_imbalance(
    bids: list[Level], asks: list[Level], n: int, decay: float = 0.0
) -> float | None:
    if n <= 0:
        raise ValueError("n must be positive")
    if decay < 0:
        raise ValueError("decay must be >= 0")
    vb = sum(q * math.exp(-decay * i) for i, (_, q) in enumerate(bids[:n]))
    va = sum(q * math.exp(-decay * i) for i, (_, q) in enumerate(asks[:n]))
    total = vb + va
    return None if total <= 0 else (vb - va) / total


def imbalance_within_bps(
    bids: list[Level], asks: list[Level], mid: float, bps: float
) -> float | None:
    """OBI over levels priced within +/- ``bps`` basis points of the mid-price."""
    if mid <= 0 or bps <= 0:
        raise ValueError("mid and bps must be positive")
    lo, hi = mid * (1 - bps / 1e4), mid * (1 + bps / 1e4)
    vb = sum(q for p, q in bids if p >= lo)
    va = sum(q for p, q in asks if p <= hi)
    total = vb + va
    return None if total <= 0 else (vb - va) / total


def multi_depth_imbalance(
    bids: list[Level], asks: list[Level], depths: tuple[int, ...] = (1, 5, 10, 20)
) -> dict[int, float | None]:
    return {n: order_book_imbalance(bids, asks, n) for n in depths}
