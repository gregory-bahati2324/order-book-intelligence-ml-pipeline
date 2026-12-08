"""Spread analytics.

    spread_abs = P_ask - P_bid
    spread_bps = 10_000 * spread_abs / P_mid
    change     = spread_abs(now) - spread_abs(previous observation)
    volatility = sample std-dev of spread_abs over a rolling time window

Update frequency: every book event. Limitation: on crypto perpetuals the spread is often
pinned at one tick, so spread_abs/volatility are frequently 0; widening is the signal.
"""

from __future__ import annotations

from app.utils.rolling import RollingWindow


def spread_abs(bid_px: float, ask_px: float) -> float:
    return ask_px - bid_px


def spread_bps(bid_px: float, ask_px: float) -> float:
    mid = (bid_px + ask_px) / 2
    if mid <= 0:
        raise ValueError("mid price must be positive")
    return 1e4 * (ask_px - bid_px) / mid


class SpreadTracker:
    def __init__(self, window_ms: int = 30_000) -> None:
        self._win = RollingWindow(window_ms)
        self._prev: float | None = None
        self.change: float | None = None

    def update(self, ts_ms: int, bid_px: float, ask_px: float) -> None:
        s = spread_abs(bid_px, ask_px)
        self.change = None if self._prev is None else s - self._prev
        self._prev = s
        self._win.add(ts_ms, s)

    @property
    def volatility(self) -> float | None:
        return self._win.std()

    @property
    def mean(self) -> float | None:
        return self._win.mean()
