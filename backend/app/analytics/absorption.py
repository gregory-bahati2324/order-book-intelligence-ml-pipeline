"""Absorption and liquidity-sweep detection (heuristic, rule-based, window-level).

Absorption: heavy one-sided aggressive volume that fails to move price, ideally with the
passive side's displayed size holding/replenishing.

  inputs over a window: buy_vol, sell_vol (aggressive), baseline_vol (typical volume for a
  window of the same length), mid_change_bps, passive displayed qty before/after.
  dominance        = (buy - sell) / (buy + sell)
  volume_multiple  = (buy + sell) / baseline
  signed_move_bps  = mid_change_bps in the direction of the aggression
  Conditions: volume_multiple >= min_volume_multiple, |dominance| >= min_dominance,
              signed_move_bps < max_move_bps.
  aggressive BUYING absorbed => "ask_absorption" (passive sellers soak it up: resistance)
  aggressive SELLING absorbed => "bid_absorption" (passive buyers soak it up: support)
  book_confirmation: passive_after / passive_before >= replenish_ratio -> True;
                     below -> False (liquidity is being consumed, not absorbed); unknown -> None.
  score in [0, 1] = (0.4*volume + 0.3*dominance + 0.3*no-follow-through) * confirmation
  factor (1.0 confirmed, 0.8 unknown, 0.5 contradicted).

Sweep: aggressive flow that consumes several passive levels and moves price.
  buy sweep: ask levels consumed >= min_levels, mid up >= min_move_bps, dominance and
  volume above thresholds. Mirror for sells.

Limitations: the score is a heuristic ranking, NOT a calibrated probability. "Absorption"
is an inference from price/volume/book behaviour; hidden (iceberg) orders and other
venues are invisible. Thresholds are asset- and horizon-dependent and must be tuned
against data (config), not trusted as universal.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.analytics.imbalance import Level


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


@dataclass(frozen=True, slots=True)
class AbsorptionConfig:
    min_volume_multiple: float = 3.0
    min_dominance: float = 0.6
    max_move_bps: float = 0.5
    replenish_ratio: float = 0.8


@dataclass(frozen=True, slots=True)
class AbsorptionSignal:
    side: str  # "ask_absorption" | "bid_absorption"
    score: float
    dominance: float
    volume_multiple: float
    signed_move_bps: float
    book_confirmation: bool | None


def detect_absorption(
    buy_vol: float,
    sell_vol: float,
    baseline_vol: float,
    mid_change_bps: float,
    passive_before: float | None = None,
    passive_after: float | None = None,
    cfg: AbsorptionConfig = AbsorptionConfig(),
) -> AbsorptionSignal | None:
    total = buy_vol + sell_vol
    if total <= 0 or baseline_vol <= 0:
        return None
    multiple = total / baseline_vol
    dominance = (buy_vol - sell_vol) / total
    if multiple < cfg.min_volume_multiple or abs(dominance) < cfg.min_dominance:
        return None
    buying = dominance > 0
    signed_move = mid_change_bps if buying else -mid_change_bps
    if signed_move >= cfg.max_move_bps:
        return None  # price followed through: not absorbed

    confirmation: bool | None = None
    if passive_before and passive_before > 0 and passive_after is not None:
        confirmation = passive_after / passive_before >= cfg.replenish_ratio
    factor = 0.8 if confirmation is None else (1.0 if confirmation else 0.5)

    vol_term = _clamp01(multiple / (2 * cfg.min_volume_multiple))
    move_term = 1.0 - _clamp01(max(signed_move, 0.0) / cfg.max_move_bps)
    score = (0.4 * vol_term + 0.3 * abs(dominance) + 0.3 * move_term) * factor
    return AbsorptionSignal(
        side="ask_absorption" if buying else "bid_absorption",
        score=_clamp01(score),
        dominance=dominance,
        volume_multiple=multiple,
        signed_move_bps=signed_move,
        book_confirmation=confirmation,
    )


def levels_consumed(prev_levels: list[Level], cur_best_price: float, side: str) -> int:
    """Number of previous passive levels now priced through.

    side='ask': previous ask levels with price < current best ask (lifted by buyers).
    side='bid': previous bid levels with price > current best bid (hit by sellers).
    """
    if side == "ask":
        return sum(1 for p, q in prev_levels if q > 0 and p < cur_best_price)
    if side == "bid":
        return sum(1 for p, q in prev_levels if q > 0 and p > cur_best_price)
    raise ValueError("side must be 'ask' or 'bid'")


@dataclass(frozen=True, slots=True)
class SweepConfig:
    min_levels: int = 3
    min_move_bps: float = 1.0
    min_volume_multiple: float = 2.0
    min_dominance: float = 0.5


@dataclass(frozen=True, slots=True)
class SweepSignal:
    side: str  # "buy_sweep" | "sell_sweep"
    score: float
    levels_consumed: int
    move_bps: float
    volume_multiple: float


def detect_sweep(
    buy_vol: float,
    sell_vol: float,
    baseline_vol: float,
    mid_change_bps: float,
    prev_ask_levels: list[Level],
    cur_best_ask: float,
    prev_bid_levels: list[Level],
    cur_best_bid: float,
    cfg: SweepConfig = SweepConfig(),
) -> SweepSignal | None:
    total = buy_vol + sell_vol
    if total <= 0 or baseline_vol <= 0:
        return None
    multiple = total / baseline_vol
    dominance = (buy_vol - sell_vol) / total
    if multiple < cfg.min_volume_multiple or abs(dominance) < cfg.min_dominance:
        return None
    if dominance > 0:
        side = "buy_sweep"
        consumed = levels_consumed(prev_ask_levels, cur_best_ask, "ask")
        move = mid_change_bps
    else:
        side = "sell_sweep"
        consumed = levels_consumed(prev_bid_levels, cur_best_bid, "bid")
        move = -mid_change_bps
    if consumed < cfg.min_levels or move < cfg.min_move_bps:
        return None
    score = (
        0.4 * _clamp01(consumed / (2 * cfg.min_levels))
        + 0.3 * _clamp01(move / (2 * cfg.min_move_bps))
        + 0.3 * _clamp01(multiple / (2 * cfg.min_volume_multiple))
    )
    return SweepSignal(side, _clamp01(score), consumed, move, multiple)
