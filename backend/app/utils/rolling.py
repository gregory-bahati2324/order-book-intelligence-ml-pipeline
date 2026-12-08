"""Small, dependency-free rolling-window helpers used by the analytics engine."""

from __future__ import annotations

import math
from collections import deque


class RollingWindow:
    """Time-windowed (ts_ms, value) series with O(1) amortized append/expire and running sum."""

    def __init__(self, window_ms: int) -> None:
        if window_ms <= 0:
            raise ValueError("window_ms must be positive")
        self.window_ms = window_ms
        self._items: deque[tuple[int, float]] = deque()
        self._sum = 0.0

    def add(self, ts_ms: int, value: float) -> None:
        self._items.append((ts_ms, value))
        self._sum += value
        self.expire(ts_ms)

    def expire(self, now_ms: int) -> None:
        cutoff = now_ms - self.window_ms
        while self._items and self._items[0][0] <= cutoff:
            _, v = self._items.popleft()
            self._sum -= v
        if not self._items:
            self._sum = 0.0  # kill accumulated float drift whenever the window empties

    @property
    def sum(self) -> float:
        return self._sum

    def __len__(self) -> int:
        return len(self._items)

    def values(self) -> list[float]:
        return [v for _, v in self._items]

    def first(self) -> tuple[int, float] | None:
        return self._items[0] if self._items else None

    def last(self) -> tuple[int, float] | None:
        return self._items[-1] if self._items else None

    def mean(self) -> float | None:
        return self._sum / len(self._items) if self._items else None

    def std(self) -> float | None:
        n = len(self._items)
        if n < 2:
            return None
        vals = self.values()
        m = sum(vals) / n
        return math.sqrt(sum((v - m) ** 2 for v in vals) / (n - 1))


class EwmaStats:
    """Exponentially weighted mean/variance for z-scoring against a recent baseline."""

    def __init__(self, alpha: float = 0.05) -> None:
        if not 0 < alpha <= 1:
            raise ValueError("alpha must be in (0, 1]")
        self.alpha = alpha
        self.mean = 0.0
        self.var = 0.0
        self.n = 0

    def zscore(self, x: float) -> float | None:
        """z-score of x against the baseline *before* x is absorbed."""
        if self.n < 2 or self.var <= 0:
            return None
        return (x - self.mean) / math.sqrt(self.var)

    def update(self, x: float) -> None:
        if self.n == 0:
            self.mean, self.var = x, 0.0
        else:
            d = x - self.mean
            self.mean += self.alpha * d
            self.var = (1 - self.alpha) * (self.var + self.alpha * d * d)
        self.n += 1
