import asyncio
import time

import httpx
import pytest

from app.orderbook.engine import OrderBook
from app.storage.reader import read_stream
from app.storage.schemas import heatmap_row
from app.storage.writer import ParquetStreamWriter
from tests.helpers import T0_MS, make_stream, wait_for
from tests.test_api_e2e import stack, wait_ready

# ----------------------------------------------------------------- engine


def test_bucketed_liquidity_known_answers():
    b = OrderBook()
    b.load(
        [(100.3, 1.0), (100.25, 2.0), (99.9, 4.0), (90.0, 9.0)],
        [(100.4, 1.0), (100.45, 3.0), (101.0, 5.0), (120.0, 9.0)],
    )
    bids, asks = b.bucketed_liquidity(0.1, 50)  # +/-50 bps of mid 100.35 -> [99.85, 100.85]
    assert bids == [(100.3, 1.0), (100.2, 2.0), (99.9, 4.0)]  # best first; 90 is out of range
    assert asks == [(100.4, 4.0)]  # 100.4 and 100.45 share a bucket; 101 and 120 are out
    wide_b, wide_a = b.bucketed_liquidity(1.0, 2000)
    assert wide_b == [(100.0, 3.0), (99.0, 4.0), (90.0, 9.0)]  # 100.3 + 100.25 -> bucket 100
    assert wide_a == [(100.0, 4.0), (101.0, 5.0), (120.0, 9.0)]


def test_bucketed_liquidity_is_exact_at_float_boundaries_and_conserves_quantity():
    b = OrderBook()
    b.load(
        [(100.0 - 0.1 * i, 1.0) for i in range(100)], [(100.1 + 0.1 * i, 2.0) for i in range(100)]
    )
    bids, asks = b.bucketed_liquidity(0.5, 10_000)
    assert sum(q for _, q in bids) == pytest.approx(100.0)  # nothing lost or double counted
    assert sum(q for _, q in asks) == pytest.approx(200.0)
    assert bids[0] == (100.0, 1.0)  # the touch bucket holds only the 100.0 level
    assert all(abs(q - 5.0) < 1e-9 for _, q in bids[1:-1])  # five 0.1-ticks per full bucket


def test_bucketed_liquidity_validation_and_empty():
    b = OrderBook()
    assert b.bucketed_liquidity(1.0, 10) == ([], [])
    with pytest.raises(ValueError):
        b.bucketed_liquidity(0.0, 10)
    with pytest.raises(ValueError):
        b.bucketed_liquidity(1.0, 0)


def test_heatmap_stream_roundtrip(tmp_path):
    w = ParquetStreamWriter(tmp_path, "heatmap")
    ns = T0_MS * 1_000_000
    assert w.add(heatmap_row("x", "BTCUSDT", ns, 7, 100.5, 1.0, [(100.0, 3.0)], [(101.0, 4.0)]))
    w.flush()
    df = read_stream(tmp_path, "heatmap", "BTCUSDT")
    r = df.row(0, named=True)
    assert r["bid_levels"] == [{"price": 100.0, "qty": 3.0}] and r["mid_price"] == 100.5


# ------------------------------------------------------------- API


async def test_heatmap_endpoint_matches_the_book(tmp_path):
    stream = make_stream(120, seed=3)
    # tiny rows (0.5) and a wide stored range so the whole synthetic book is captured
    async with stack(
        tmp_path, stream, [20], [(0, 120)],
        heatmap_interval_s=0.1, heatmap_bucket=0.5, heatmap_range_bps=2000,
    ) as (app, port, srv):  # fmt: skip
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
            await wait_ready(c)
            pipe = app.state.runtime.symbols["BTCUSDT"].collector.pipeline
            await wait_for(lambda: pipe.depth_events >= 120, 10)
            # let the book go static, then only look at samples taken after that point
            await asyncio.sleep(0.5)
            settled_ms = int(time.time() * 1000)
            await asyncio.sleep(1.3)
            await wait_for(
                lambda: app.state.runtime.storage.stats()["rows_written"]["heatmap"] >= 6, 15
            )
            q = {"start_ms": settled_ms, "end_ms": settled_ms + 60_000, "interval_s": 1}
            body = {}
            end = time.monotonic() + 10
            while time.monotonic() < end:
                r = await c.get("/api/v1/market/heatmap/BTCUSDT", params=q)
                assert r.status_code == 200
                body = r.json()
                if body["times"]:
                    break
                await asyncio.sleep(0.2)
            assert body["bucket_size"] == 0.5 and body["interval_s"] == 1
            assert body["times"] == sorted(body["times"]) and body["prices"] == sorted(
                body["prices"]
            )
            assert body["cells"] == len(body["bid"]) + len(body["ask"]) > 0
            assert len(body["mid"]) == len(body["times"])
            mid = stream.truth.mid_price
            for t_i, pi, qty in body["bid"]:
                assert body["prices"][pi] <= mid and qty > 0 and 0 <= t_i < len(body["times"])
            for _t_i, pi, qty in body["ask"]:
                assert body["prices"][pi] + 0.5 > mid and qty > 0
            # the book is static after the stream ends, so every column equals the truth
            last = len(body["times"]) - 1
            got_bid = sum(q for t_i, _, q in body["bid"] if t_i == last)
            lo = mid * (1 - 0.2)
            want_bid = sum(qty for p, qty in stream.truth.top_bids(1000) if p >= lo)
            assert got_bid == pytest.approx(want_bid)
            got_ask = sum(q for t_i, _, q in body["ask"] if t_i == last)
            hi = mid * 1.2
            assert got_ask == pytest.approx(
                sum(qty for p, qty in stream.truth.top_asks(1000) if p <= hi)
            )

            # merging widens rows and conserves quantity
            r = await c.get("/api/v1/market/heatmap/BTCUSDT", params={**q, "merge": 4})
            m = r.json()
            assert m["bucket_size"] == 2.0 and len(m["prices"]) < len(body["prices"])
            assert sum(x[2] for x in m["bid"] if x[0] == last) == pytest.approx(got_bid)

            # guards
            def get(**p):
                return c.get("/api/v1/market/heatmap/BTCUSDT", params=p)

            assert (await get(start_ms=10, end_ms=5)).status_code == 422
            assert (await get(start_ms=0, end_ms=10**12)).status_code == 422
            assert (await get(start_ms=0, end_ms=21_000_000, interval_s=1)).status_code == 422
            assert (await get(merge=0)).status_code == 422
            empty = (await get(start_ms=1_000, end_ms=60_000)).json()
            assert empty["times"] == [] and empty["cells"] == 0

            sym = (await c.get("/api/v1/market/symbols")).json()
            assert sym["data_source"] == "live"


async def test_live_heatmap_channel_end_to_end(tmp_path):
    import json

    import websockets

    stream = make_stream(80, seed=6)
    async with stack(
        tmp_path, stream, [10], [(0, 80)],
        heatmap_interval_s=0.1, heatmap_bucket=0.5, heatmap_range_bps=2000,
    ) as (app, port, srv):  # fmt: skip
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
            await wait_ready(c)
        async with websockets.connect(f"ws://127.0.0.1:{port}/ws/v1/market/BTCUSDT") as ws:
            await ws.recv()
            await ws.send(json.dumps({"op": "subscribe", "channels": ["heatmap"]}))
            cols = []
            while len(cols) < 3:
                m = json.loads(await asyncio.wait_for(ws.recv(), 5))
                if m["type"] == "heatmap":
                    cols.append(m)
            assert [c_["seq"] for c_ in cols] == sorted(c_["seq"] for c_ in cols)
            col = cols[-1]
            assert col["bucket"] == 0.5 and col["bids"] and col["asks"]
            assert all(p <= col["mid"] for p, _ in col["bids"])
            assert all(p + 0.5 > col["mid"] for p, _ in col["asks"])
            mid = stream.truth.mid_price
            assert col["mid"] == pytest.approx(mid)
