"""Parquet schemas and row builders.

Four streams are persisted:

* ``depth``     raw diff-depth events, exactly as received (plus local receive time).
* ``trades``    aggregate trades with the derived aggressor side.
* ``baselines`` full REST snapshots taken at every (re)synchronization. Together with the
                raw ``depth`` events they are enough to reproduce book state exactly.
* ``snapshots`` periodic top-N samples of the synchronized book (heatmap / features).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import polars as pl
import pyarrow as pa

from app.exchanges.binance.models import AggTrade, DepthEvent, DepthSnapshot, PriceLevel

LEVEL_TYPE = pa.list_(pa.struct([("price", pa.float64()), ("qty", pa.float64())]))


def _f(name: str, typ: pa.DataType, required: bool = True) -> pa.Field:
    return pa.field(name, typ, nullable=not required)


DEPTH_SCHEMA = pa.schema(
    [
        _f("exchange", pa.string()),
        _f("symbol", pa.string()),
        _f("event_time_ms", pa.int64()),
        _f("transaction_time_ms", pa.int64()),
        _f("recv_time_ns", pa.int64()),
        _f("first_update_id", pa.int64()),
        _f("final_update_id", pa.int64()),
        _f("prev_final_update_id", pa.int64()),
        _f("bids", LEVEL_TYPE),
        _f("asks", LEVEL_TYPE),
        _f("raw", pa.string(), required=False),
    ]
)

TRADE_SCHEMA = pa.schema(
    [
        _f("exchange", pa.string()),
        _f("symbol", pa.string()),
        _f("trade_id", pa.int64()),
        _f("price", pa.float64()),
        _f("quantity", pa.float64()),
        _f("trade_time_ms", pa.int64()),
        _f("event_time_ms", pa.int64()),
        _f("recv_time_ns", pa.int64()),
        _f("buyer_is_maker", pa.bool_()),
        _f("aggressor", pa.string()),
    ]
)

BASELINE_SCHEMA = pa.schema(
    [
        _f("exchange", pa.string()),
        _f("symbol", pa.string()),
        _f("recv_time_ns", pa.int64()),
        _f("last_update_id", pa.int64()),
        _f("bids", LEVEL_TYPE),
        _f("asks", LEVEL_TYPE),
    ]
)

SNAPSHOT_SCHEMA = pa.schema(
    [
        _f("exchange", pa.string()),
        _f("symbol", pa.string()),
        _f("recv_time_ns", pa.int64()),
        _f("last_update_id", pa.int64()),
        _f("best_bid", pa.float64()),
        _f("best_ask", pa.float64()),
        _f("mid_price", pa.float64()),
        _f("spread", pa.float64()),
        _f("bid_levels", LEVEL_TYPE),
        _f("ask_levels", LEVEL_TYPE),
        _f("sync_status", pa.string()),
    ]
)


HEATMAP_SCHEMA = pa.schema(
    [
        _f("exchange", pa.string()),
        _f("symbol", pa.string()),
        _f("recv_time_ns", pa.int64()),
        _f("last_update_id", pa.int64()),
        _f("mid_price", pa.float64()),
        _f("bucket", pa.float64()),
        _f("bid_levels", LEVEL_TYPE),  # price = bucket lower bound, qty = summed displayed qty
        _f("ask_levels", LEVEL_TYPE),
    ]
)


@dataclass(frozen=True, slots=True)
class StreamSpec:
    name: str
    schema: pa.Schema
    ts_ms: Callable[[dict], int]  # row -> timestamp in ms, used for partitioning
    ts_expr: pl.Expr  # same, as a polars expression, used for read-time filtering
    dedup_key: str | None  # column that identifies an event uniquely
    sort_key: str


def _ns_to_ms(row: dict) -> int:
    return int(row["recv_time_ns"] // 1_000_000)


STREAMS: dict[str, StreamSpec] = {
    "depth": StreamSpec(
        "depth",
        DEPTH_SCHEMA,
        lambda r: int(r["event_time_ms"]),
        pl.col("event_time_ms"),
        "final_update_id",
        "final_update_id",
    ),
    "trades": StreamSpec(
        "trades",
        TRADE_SCHEMA,
        lambda r: int(r["trade_time_ms"]),
        pl.col("trade_time_ms"),
        "trade_id",
        "trade_id",
    ),
    "baselines": StreamSpec(
        "baselines",
        BASELINE_SCHEMA,
        _ns_to_ms,
        pl.col("recv_time_ns") // 1_000_000,
        None,
        "recv_time_ns",
    ),
    "snapshots": StreamSpec(
        "snapshots",
        SNAPSHOT_SCHEMA,
        _ns_to_ms,
        pl.col("recv_time_ns") // 1_000_000,
        None,
        "recv_time_ns",
    ),
    "heatmap": StreamSpec(
        "heatmap",
        HEATMAP_SCHEMA,
        _ns_to_ms,
        pl.col("recv_time_ns") // 1_000_000,
        None,
        "recv_time_ns",
    ),
}


def _levels(levels: tuple[PriceLevel, ...] | list[PriceLevel]) -> list[dict[str, float]]:
    return [{"price": p, "qty": q} for p, q in levels]


def depth_row(ev: DepthEvent, exchange: str, raw: str | None = None) -> dict:
    return {
        "exchange": exchange,
        "symbol": ev.symbol,
        "event_time_ms": ev.event_time_ms,
        "transaction_time_ms": ev.transaction_time_ms,
        "recv_time_ns": ev.recv_time_ns,
        "first_update_id": ev.first_update_id,
        "final_update_id": ev.final_update_id,
        "prev_final_update_id": ev.prev_final_update_id,
        "bids": _levels(ev.bids),
        "asks": _levels(ev.asks),
        "raw": raw,
    }


def trade_row(t: AggTrade, exchange: str) -> dict:
    return {
        "exchange": exchange,
        "symbol": t.symbol,
        "trade_id": t.trade_id,
        "price": t.price,
        "quantity": t.quantity,
        "trade_time_ms": t.trade_time_ms,
        "event_time_ms": t.event_time_ms,
        "recv_time_ns": t.recv_time_ns,
        "buyer_is_maker": t.buyer_is_maker,
        "aggressor": t.aggressor.value,
    }


def baseline_row(snap: DepthSnapshot, exchange: str, recv_time_ns: int) -> dict:
    return {
        "exchange": exchange,
        "symbol": snap.symbol,
        "recv_time_ns": recv_time_ns,
        "last_update_id": snap.last_update_id,
        "bids": _levels(snap.bids),
        "asks": _levels(snap.asks),
    }


def snapshot_row(
    exchange: str,
    symbol: str,
    recv_time_ns: int,
    last_update_id: int,
    bids: list[PriceLevel],
    asks: list[PriceLevel],
    sync_status: str = "synced",
) -> dict:
    best_bid, best_ask = bids[0][0], asks[0][0]
    return {
        "exchange": exchange,
        "symbol": symbol,
        "recv_time_ns": recv_time_ns,
        "last_update_id": last_update_id,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "mid_price": (best_bid + best_ask) / 2,
        "spread": best_ask - best_bid,
        "bid_levels": _levels(bids),
        "ask_levels": _levels(asks),
        "sync_status": sync_status,
    }


def heatmap_row(
    exchange: str,
    symbol: str,
    recv_time_ns: int,
    last_update_id: int,
    mid_price: float,
    bucket: float,
    bids: list[PriceLevel],
    asks: list[PriceLevel],
) -> dict:
    return {
        "exchange": exchange,
        "symbol": symbol,
        "recv_time_ns": recv_time_ns,
        "last_update_id": last_update_id,
        "mid_price": mid_price,
        "bucket": bucket,
        "bid_levels": _levels(bids),
        "ask_levels": _levels(asks),
    }
