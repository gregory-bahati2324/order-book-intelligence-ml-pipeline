"""Shared helpers: synthetic Binance-style frames and a polling wait."""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass

import orjson

from app.exchanges.binance.models import DepthSnapshot
from app.orderbook.engine import OrderBook

T0_MS = 1_700_000_000_000  # 2023-11-14T22:13:20Z


async def wait_for(pred, limit_s: float = 3.0) -> None:
    end = asyncio.get_running_loop().time() + limit_s
    while not pred():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.005)


def depth_frame(U, u, pu, bids, asks, event_ms, symbol="BTCUSDT") -> bytes:
    data = {
        "e": "depthUpdate",
        "E": event_ms,
        "T": event_ms - 2,
        "s": symbol,
        "U": U,
        "u": u,
        "pu": pu,
        "b": [[repr(p), repr(q)] for p, q in bids],
        "a": [[repr(p), repr(q)] for p, q in asks],
    }
    return orjson.dumps({"stream": f"{symbol.lower()}@depth@100ms", "data": data})


def trade_frame(trade_id, price, qty, maker, event_ms, symbol="BTCUSDT") -> bytes:
    data = {
        "e": "aggTrade",
        "E": event_ms,
        "a": trade_id,
        "s": symbol,
        "p": repr(price),
        "q": repr(qty),
        "f": trade_id,
        "l": trade_id,
        "T": event_ms - 1,
        "m": maker,
    }
    return orjson.dumps({"stream": f"{symbol.lower()}@aggTrade", "data": data})


@dataclass
class SyntheticStream:
    frames: list[bytes]
    snapshots: dict[int, DepthSnapshot]  # frame index -> exact book state after that frame
    final_ids: list[int]
    truth: OrderBook  # state after the last frame


def make_stream(n: int, seed: int = 7, start_id: int = 1000) -> SyntheticStream:
    rng = random.Random(seed)
    truth = OrderBook()
    init_b = [(100.0 - 0.5 * i, 1.0 + i) for i in range(30)]
    init_a = [(100.5 + 0.5 * i, 1.0 + i) for i in range(30)]
    truth.load(init_b, init_a)
    frames, snaps, finals = [], {}, []
    prev_u = start_id
    for i in range(n):
        first = prev_u + 1
        last = first + rng.randint(0, 2)
        bids = [
            (100.0 - 0.5 * rng.randint(0, 35), float(rng.choice([0, 0, 1, 3, 8]))) for _ in range(3)
        ]
        asks = [
            (100.5 + 0.5 * rng.randint(0, 35), float(rng.choice([0, 0, 1, 3, 8]))) for _ in range(3)
        ]
        truth.apply(bids, asks)
        frames.append(depth_frame(first, last, prev_u, bids, asks, T0_MS + i * 100))
        snaps[i] = DepthSnapshot(
            "BTCUSDT", last, 0, 0, tuple(truth.top_bids(1000)), tuple(truth.top_asks(1000))
        )
        finals.append(last)
        prev_u = last
    return SyntheticStream(frames, snaps, finals, truth)
