"""Exchange-independent local order book.

Each side is a SortedDict keyed so that iteration order is best-first
(bids keyed by -price). Updates are O(log n); top-N is O(N); there is no
full re-sort per event. Prices are floats parsed from exchange strings:
equal strings always map to the identical float, so level deletion is exact.
"""

from __future__ import annotations

import math
from collections.abc import Iterable

from sortedcontainers import SortedDict

PriceLevel = tuple[float, float]


class OrderBook:
    def __init__(self) -> None:
        self._bids: SortedDict[float, float] = SortedDict()  # key = -price
        self._asks: SortedDict[float, float] = SortedDict()  # key = price

    def clear(self) -> None:
        self._bids.clear()
        self._asks.clear()

    def load(self, bids: Iterable[PriceLevel], asks: Iterable[PriceLevel]) -> None:
        self.clear()
        self.apply(bids, asks)

    def apply(self, bids: Iterable[PriceLevel], asks: Iterable[PriceLevel]) -> None:
        for price, qty in bids:
            self._set(self._bids, -price, qty)
        for price, qty in asks:
            self._set(self._asks, price, qty)

    @staticmethod
    def _set(side: SortedDict, key: float, qty: float) -> None:
        if qty == 0:
            side.pop(key, None)
        else:
            side[key] = qty

    def qty_at(self, side: str, price: float) -> float:
        """Displayed quantity at an exact price (0.0 when there is no such level)."""
        if side == "bid":
            return self._bids.get(-price, 0.0)
        if side == "ask":
            return self._asks.get(price, 0.0)
        raise ValueError("side must be 'bid' or 'ask'")

    @property
    def best_bid(self) -> PriceLevel | None:
        if not self._bids:
            return None
        k, q = self._bids.peekitem(0)
        return (-k, q)

    @property
    def best_ask(self) -> PriceLevel | None:
        if not self._asks:
            return None
        return self._asks.peekitem(0)

    @property
    def mid_price(self) -> float | None:
        bb, ba = self.best_bid, self.best_ask
        return None if bb is None or ba is None else (bb[0] + ba[0]) / 2

    @property
    def spread(self) -> float | None:
        bb, ba = self.best_bid, self.best_ask
        return None if bb is None or ba is None else ba[0] - bb[0]

    @property
    def is_crossed(self) -> bool:
        s = self.spread
        return s is not None and s <= 0

    def top_bids(self, n: int) -> list[PriceLevel]:
        out: list[PriceLevel] = []
        for k in self._bids.islice(0, n):
            out.append((-k, self._bids[k]))
        return out

    def top_asks(self, n: int) -> list[PriceLevel]:
        return [(k, self._asks[k]) for k in self._asks.islice(0, n)]

    def depth_volume(self, n: int) -> tuple[float, float]:
        """Total displayed (bid, ask) quantity over the top n levels."""
        return (
            sum(q for _, q in self.top_bids(n)),
            sum(q for _, q in self.top_asks(n)),
        )

    def bucketed_liquidity(
        self, bucket: float, range_bps: float
    ) -> tuple[list[PriceLevel], list[PriceLevel]]:
        """Displayed quantity aggregated into fixed-width price buckets within +/-range_bps
        of the mid-price. Returns (bids best-first, asks best-first) as
        (bucket_lower_bound_price, total_qty). Used for the liquidity heatmap, which needs
        depth by *price distance*, not by level count."""
        if bucket <= 0 or range_bps <= 0:
            raise ValueError("bucket and range_bps must be positive")
        mid = self.mid_price
        if mid is None:
            return [], []
        lo = mid * (1 - range_bps / 1e4)
        hi = mid * (1 + range_bps / 1e4)

        def idx(price: float) -> int:
            # round() first: 100.3 / 0.1 == 1002.9999999999999 would floor to the wrong bucket
            return math.floor(round(price / bucket, 6))

        bids: dict[int, float] = {}
        for key in self._bids.irange(maximum=-lo):
            i = idx(-key)
            bids[i] = bids.get(i, 0.0) + self._bids[key]
        asks: dict[int, float] = {}
        for key in self._asks.irange(maximum=hi):
            i = idx(key)
            asks[i] = asks.get(i, 0.0) + self._asks[key]
        return (
            [(round(i * bucket, 10), q) for i, q in bids.items()],
            [(round(i * bucket, 10), q) for i, q in asks.items()],
        )

    @property
    def n_bid_levels(self) -> int:
        return len(self._bids)

    @property
    def n_ask_levels(self) -> int:
        return len(self._asks)
