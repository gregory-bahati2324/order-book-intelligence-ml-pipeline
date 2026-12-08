"""Order flow imbalance (OFI) and trade delta.

OFI (Cont, Kukanov & Stoikov, 2014, "The Price Impact of Order Book Events"), best level.
For consecutive top-of-book observations n-1 -> n:

    e_n = q^b_n * 1[P^b_n >= P^b_{n-1}] - q^b_{n-1} * 1[P^b_n <= P^b_{n-1}]
        - q^a_n * 1[P^a_n <= P^a_{n-1}] + q^a_{n-1} * 1[P^a_n >= P^a_{n-1}]

OFI over a window is the sum of e_n. Positive = net demand at the touch. It is a *flow*
measure (changes in queues), unlike static OBI. The paper finds price change is roughly
linear in OFI with slope inversely proportional to depth, so ``scaled`` divides by the
window's mean touch depth.

Trade delta uses aggressive volume: an aggTrade with buyer_is_maker=true is an aggressive
SELL (the seller crossed the spread), buyer_is_maker=false an aggressive BUY.

Limitations: with sampled (not per-event) book updates, OFI misses intermediate queue
changes; aggTrade merges fills of one taker order; delta ignores hidden/iceberg size.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.utils.rolling import RollingWindow


@dataclass(frozen=True, slots=True)
class TopOfBook:
    bid_px: float
    bid_qty: float
    ask_px: float
    ask_qty: float


def ofi_increment(prev: TopOfBook, cur: TopOfBook) -> float:
    e = 0.0
    if cur.bid_px >= prev.bid_px:
        e += cur.bid_qty
    if cur.bid_px <= prev.bid_px:
        e -= prev.bid_qty
    if cur.ask_px <= prev.ask_px:
        e -= cur.ask_qty
    if cur.ask_px >= prev.ask_px:
        e += prev.ask_qty
    return e


class OFIAccumulator:
    def __init__(self, window_ms: int) -> None:
        self._ofi = RollingWindow(window_ms)
        self._depth = RollingWindow(window_ms)
        self._prev: TopOfBook | None = None

    def reset(self) -> None:
        """Forget the previous observation (call after a resync: the gap is unknowable)."""
        self._prev = None

    def update(self, ts_ms: int, cur: TopOfBook) -> float | None:
        inc = None
        if self._prev is not None:
            inc = ofi_increment(self._prev, cur)
            self._ofi.add(ts_ms, inc)
        self._depth.add(ts_ms, (cur.bid_qty + cur.ask_qty) / 2)
        self._prev = cur
        return inc

    def value(self, now_ms: int) -> float:
        self._ofi.expire(now_ms)
        return self._ofi.sum

    def scaled(self, now_ms: int) -> float | None:
        """OFI divided by mean touch depth over the window (dimensionless).

        None when the window holds no OFI observation at all (e.g. right after start or a
        reset): "nothing observed yet" is not the same as "observed zero flow", and must
        not be fed to the pressure score as a neutral reading.
        """
        self._ofi.expire(now_ms)
        self._depth.expire(now_ms)
        d = self._depth.mean()
        if not d or len(self._ofi) == 0:
            return None
        return self._ofi.sum / d


class TradeDelta:
    """Rolling aggressive buy/sell volume, net delta, and a running cumulative delta."""

    def __init__(self, window_ms: int) -> None:
        self._buy = RollingWindow(window_ms)
        self._sell = RollingWindow(window_ms)
        self.cvd = 0.0

    def add_trade(self, ts_ms: int, qty: float, is_buy: bool) -> None:
        if qty <= 0:
            raise ValueError("qty must be positive")
        if is_buy:
            self._buy.add(ts_ms, qty)
            self.cvd += qty
        else:
            self._sell.add(ts_ms, qty)
            self.cvd -= qty

    def expire(self, now_ms: int) -> None:
        self._buy.expire(now_ms)
        self._sell.expire(now_ms)

    def buy_volume(self, now_ms: int) -> float:
        self._buy.expire(now_ms)
        return self._buy.sum

    def sell_volume(self, now_ms: int) -> float:
        self._sell.expire(now_ms)
        return self._sell.sum

    def delta(self, now_ms: int) -> float:
        return self.buy_volume(now_ms) - self.sell_volume(now_ms)

    def delta_ratio(self, now_ms: int) -> float | None:
        """(buy - sell) / (buy + sell) in [-1, 1]; None when no trades in the window."""
        b, s = self.buy_volume(now_ms), self.sell_volume(now_ms)
        return None if b + s <= 0 else (b - s) / (b + s)

    def trade_count(self, now_ms: int) -> int:
        self.expire(now_ms)
        return len(self._buy) + len(self._sell)
