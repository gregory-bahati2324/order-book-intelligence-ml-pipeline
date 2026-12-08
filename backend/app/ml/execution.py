"""Dataset B (future limit-order execution research): record definitions ONLY.

No fill simulator exists yet and nothing here produces outcomes. A price touching a limit
price is NOT evidence of a fill. Level-2 data does not reveal queue position, so every
queue field is an estimate with an explicit range. See docs/ml/EXECUTION_RESEARCH.md.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.exchanges.binance.models import Side


class FillStatus(StrEnum):
    UNKNOWN = "unknown"  # the data cannot decide
    NOT_FILLED = "not_filled"
    PARTIAL = "partial"
    FILLED = "filled"


class CancelReason(StrEnum):
    NONE = "none"
    LIFETIME_EXPIRED = "lifetime_expired"
    REPRICED = "repriced"
    DATA_GAP = "data_gap"


@dataclass(frozen=True, slots=True)
class ExecutionCandidate:
    candidate_id: str
    replay_run_id: str
    symbol: str
    decision_ts_ms: int  # joins to features / movement_labels
    segment_id: int
    side: Side
    limit_price: float
    offset_ticks: int  # from the same-side best quote; positive = more passive
    tick_size: float
    quantity: float
    lifetime_ms: int
    displayed_qty_ahead: float | None = None  # at the limit price at decision time


@dataclass(frozen=True, slots=True)
class ExecutionOutcome:
    candidate_id: str
    simulator_version: str
    fill_status: FillStatus
    est_fill_time_ms: int | None
    est_filled_qty: float | None
    queue_ahead_low: float | None  # optimistic bound
    queue_ahead_high: float | None  # conservative bound
    markout_bps_1s: float | None
    markout_bps_5s: float | None
    adverse_selection_bps: float | None
    fees_bps: float | None
    funding_bps: float | None
    net_outcome_bps: float | None
    cancel_reason: CancelReason
    reprice_count: int = 0
