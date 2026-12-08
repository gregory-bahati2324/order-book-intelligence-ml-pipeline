"""Exchange-level event models for Binance USD-M Futures public streams."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"


PriceLevel = tuple[float, float]  # (price, absolute quantity)


@dataclass(frozen=True, slots=True)
class DepthEvent:
    """Diff depth update. Quantities are absolute; 0 means delete the level."""

    symbol: str
    event_time_ms: int
    transaction_time_ms: int
    first_update_id: int  # U
    final_update_id: int  # u
    prev_final_update_id: int  # pu
    bids: tuple[PriceLevel, ...]
    asks: tuple[PriceLevel, ...]
    recv_time_ns: int = 0


@dataclass(frozen=True, slots=True)
class DepthSnapshot:
    symbol: str
    last_update_id: int
    event_time_ms: int
    transaction_time_ms: int
    bids: tuple[PriceLevel, ...]
    asks: tuple[PriceLevel, ...]


@dataclass(frozen=True, slots=True)
class AggTrade:
    symbol: str
    trade_id: int
    price: float
    quantity: float
    trade_time_ms: int
    event_time_ms: int
    buyer_is_maker: bool
    recv_time_ns: int = 0

    @property
    def aggressor(self) -> Side:
        # m == True: the buyer is the maker, so the SELLER hit the bid (aggressive sell).
        return Side.SELL if self.buyer_is_maker else Side.BUY
