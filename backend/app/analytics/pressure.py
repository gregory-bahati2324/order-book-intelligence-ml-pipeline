"""Market pressure score.

Combines FIVE signal groups. Inputs that are (near-)collinear are placed in the SAME group
and averaged, never summed, to avoid double counting:

  book_depth   mean of OBI at 5/10/20 levels (they share most of their volume)
  top_of_book  OBI_1  -- ALSO stands for the simple microprice, because
               P_micro - P_mid = (spread/2) * OBI_1 exactly (see microprice.py)
  order_flow   tanh(scaled OFI / ofi_scale)           (flow of queue changes at the touch)
  trade_flow   trade delta ratio (aggressive buy-sell)/(buy+sell); excluded when the window
               has fewer than min_trade_count trades
  momentum     tanh(short-term mid return in bps / momentum_scale_bps)

Each group value is in [-1, 1]. With weights w_g renormalized over the groups that are
available:  score = sum(w_g * x_g) / sum(w_g)  in [-1, 1].

  direction: "bullish" if score >= neutral_threshold, "bearish" if <= -threshold, else
             "neutral"; "unavailable" when the book is not synchronized or no group has data.
  strength:  |score|
  quality:   completeness * agreement * spread_factor, in [0, 1], where
               completeness = available weight / total weight
               agreement    = weight share of groups whose sign matches the direction
                              (neutral: 1 - |score|/threshold)
               spread_factor = 1, or max_spread_bps/spread_bps (floored at 0.3) if the
                              spread is unusually wide.

IMPORTANT: the score is an uncalibrated, rule-based summary. It is NOT a probability of a
price move, and the default weights are untuned priors that should be validated (e.g. via
the ML/evaluation pipeline) before being relied upon. Trend labels compare the score now
with the oldest score inside a short window.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field

DEFAULT_WEIGHTS = {
    "book_depth": 0.20,
    "top_of_book": 0.15,
    "order_flow": 0.30,
    "trade_flow": 0.25,
    "momentum": 0.10,
}


@dataclass(frozen=True, slots=True)
class PressureConfig:
    weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    ofi_scale: float = 1.0
    momentum_scale_bps: float = 2.0
    neutral_threshold: float = 0.15
    min_trade_count: int = 5
    max_spread_bps: float = 5.0
    trend_delta: float = 0.10
    trend_window_ms: int = 5_000


@dataclass(frozen=True, slots=True)
class PressureInputs:
    obi_1: float | None = None
    obi_5: float | None = None
    obi_10: float | None = None
    obi_20: float | None = None
    ofi_scaled: float | None = None
    trade_delta_ratio: float | None = None
    trade_count: int = 0
    momentum_bps: float | None = None
    spread_bps: float | None = None
    synced: bool = True


@dataclass(frozen=True, slots=True)
class Contribution:
    value: float  # group value in [-1, 1]
    weight: float  # renormalized weight
    contribution: float  # weight * value


@dataclass(slots=True)
class PressureReading:
    ts_ms: int
    direction: str
    score: float
    strength: float
    quality: float
    contributions: dict[str, Contribution]
    labels: list[str] = field(default_factory=list)


def _group_values(inp: PressureInputs, cfg: PressureConfig) -> dict[str, float]:
    g: dict[str, float] = {}
    depth = [v for v in (inp.obi_5, inp.obi_10, inp.obi_20) if v is not None]
    if depth:
        g["book_depth"] = sum(depth) / len(depth)
    if inp.obi_1 is not None:
        g["top_of_book"] = inp.obi_1
    if inp.ofi_scaled is not None:
        g["order_flow"] = math.tanh(inp.ofi_scaled / cfg.ofi_scale)
    if inp.trade_delta_ratio is not None and inp.trade_count >= cfg.min_trade_count:
        g["trade_flow"] = inp.trade_delta_ratio
    if inp.momentum_bps is not None:
        g["momentum"] = math.tanh(inp.momentum_bps / cfg.momentum_scale_bps)
    return g


def compute_pressure(
    ts_ms: int, inp: PressureInputs, cfg: PressureConfig = PressureConfig()
) -> PressureReading:
    if not inp.synced:
        return PressureReading(ts_ms, "unavailable", 0.0, 0.0, 0.0, {}, ["book_not_synced"])
    values = _group_values(inp, cfg)
    wsum = sum(cfg.weights.get(k, 0.0) for k in values)
    if not values or wsum <= 0:
        return PressureReading(ts_ms, "unavailable", 0.0, 0.0, 0.0, {}, ["no_data"])

    contribs = {
        k: Contribution(v, cfg.weights[k] / wsum, cfg.weights[k] / wsum * v)
        for k, v in values.items()
    }
    score = max(-1.0, min(1.0, sum(c.contribution for c in contribs.values())))
    thr = cfg.neutral_threshold
    direction = "bullish" if score >= thr else "bearish" if score <= -thr else "neutral"

    completeness = wsum / sum(cfg.weights.values())
    if direction == "neutral":
        agreement = max(0.0, 1.0 - abs(score) / thr)
    else:
        sign = 1.0 if score > 0 else -1.0
        agreement = sum(c.weight for c in contribs.values() if c.value * sign > 0.05)
    spread_factor = 1.0
    if inp.spread_bps is not None and inp.spread_bps > cfg.max_spread_bps:
        spread_factor = max(0.3, cfg.max_spread_bps / inp.spread_bps)
    quality = max(0.0, min(1.0, completeness * agreement * spread_factor))
    return PressureReading(ts_ms, direction, score, abs(score), quality, contribs, [direction])


class PressureTracker:
    """Adds trend labels (increasing/weakening buying or selling pressure)."""

    def __init__(self, cfg: PressureConfig = PressureConfig()) -> None:
        self.cfg = cfg
        self._hist: deque[tuple[int, float]] = deque()

    def reset(self) -> None:
        self._hist.clear()

    def update(self, ts_ms: int, inp: PressureInputs) -> PressureReading:
        reading = compute_pressure(ts_ms, inp, self.cfg)
        if reading.direction == "unavailable":
            self._hist.clear()
            return reading
        cutoff = ts_ms - self.cfg.trend_window_ms
        while self._hist and self._hist[0][0] < cutoff:
            self._hist.popleft()
        if self._hist:
            delta = reading.score - self._hist[0][1]
            d = self.cfg.trend_delta
            if reading.score > 0 and delta >= d:
                reading.labels.append("increasing_buying_pressure")
            elif reading.score < 0 and delta <= -d:
                reading.labels.append("increasing_selling_pressure")
            elif reading.score > 0 and delta <= -d:
                reading.labels.append("weakening_buying_pressure")
            elif reading.score < 0 and delta >= d:
                reading.labels.append("weakening_selling_pressure")
        self._hist.append((ts_ms, reading.score))
        return reading
