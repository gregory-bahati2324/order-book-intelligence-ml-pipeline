"""Runs the real Collector (real websockets + httpx + Parquet) against local fake
Binance servers. Exercises: connect, buffering, REST bridge, persistence, forced
disconnect, reconnect, resync with a fresh baseline, and graceful shutdown."""

import asyncio
import json
from urllib.parse import urlparse

from websockets.asyncio.server import serve

from app.config.settings import Settings
from app.ingestion.collector import Collector
from app.orderbook.synchronizer import SyncState
from app.storage.reader import read_stream
from tests.helpers import T0_MS, make_stream, trade_frame, wait_for


async def start_fake_binance(stream, snapshot_plan, ws_plan):
    """snapshot_plan: frame index used for the Nth REST call.
    ws_plan: (start, stop) frame range sent on the Nth WebSocket connection."""
    state = {"rest_calls": 0, "ws_conns": 0, "trade_conns": 0}

    async def http_handler(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        idx = snapshot_plan[min(state["rest_calls"], len(snapshot_plan) - 1)]
        state["rest_calls"] += 1
        snap = stream.snapshots[idx]
        body = json.dumps(
            {
                "lastUpdateId": snap.last_update_id,
                "E": T0_MS,
                "T": T0_MS,
                "bids": [[repr(p), repr(q)] for p, q in snap.bids],
                "asks": [[repr(p), repr(q)] for p, q in snap.asks],
            }
        ).encode()
        head = (
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n"
        )
        writer.write(head + body)
        await writer.drain()
        writer.close()

    async def ws_handler(ws):
        if urlparse(ws.request.path).path.startswith("/market"):
            # aggTrade connection (Binance serves @aggTrade on /market, @depth on /public)
            state["trade_conns"] += 1
            for i in range(0, len(stream.frames), 20):
                await ws.send(trade_frame(i + 1, 100.0, 0.1, i % 40 == 0, T0_MS + i * 100).decode())
            await asyncio.sleep(30)  # hold the connection open
            return
        n = state["ws_conns"]
        state["ws_conns"] += 1
        start, stop = ws_plan[min(n, len(ws_plan) - 1)]
        for i in range(start, stop):
            await ws.send(stream.frames[i].decode())
            if i % 10 == 0:
                await asyncio.sleep(0.005)
        if n < len(ws_plan) - 1:
            await ws.close()  # forced disconnect; the client must reconnect
        else:
            await asyncio.sleep(30)  # hold the final connection open

    http = await asyncio.start_server(http_handler, "127.0.0.1", 0)
    ws_server = await serve(ws_handler, "127.0.0.1", 0)
    http_port = http.sockets[0].getsockname()[1]
    ws_port = next(iter(ws_server.sockets)).getsockname()[1]
    return http, ws_server, http_port, ws_port, state


async def test_collector_end_to_end_with_disconnect_and_resync(tmp_path):
    stream = make_stream(220, seed=11)
    http, ws_server, http_port, ws_port, srv = await start_fake_binance(
        stream, snapshot_plan=[40, 150], ws_plan=[(0, 100), (100, 220)]
    )
    settings = Settings(
        rest_base_url=f"http://127.0.0.1:{http_port}",
        ws_base_url=f"ws://127.0.0.1:{ws_port}",
        data_dir=tmp_path,
        storage_min_free_bytes=0,
        storage_flush_interval_s=0.2,
        backoff_initial_s=0.05,
        backoff_max_s=0.1,
        snapshot_interval_s=0.05,
        snapshot_levels=10,
        ws_idle_timeout_s=5,
    )
    collector = Collector(settings, "BTCUSDT")
    run = asyncio.create_task(collector.run())
    try:
        pipe = collector.pipeline
        await wait_for(
            lambda: (
                pipe.depth_events >= 220
                and pipe.manager.state is SyncState.SYNCED
                and pipe.manager.sync.last_update_id == stream.final_ids[219]
            ),
            limit_s=15,
        )
        live = pipe.manager.synced_book()
        assert live.top_bids(30) == stream.truth.top_bids(30)
        assert live.top_asks(30) == stream.truth.top_asks(30)
        assert collector.runner.reconnects >= 1
        assert srv["ws_conns"] == 2 and srv["rest_calls"] == 2
        await asyncio.sleep(settings.snapshot_interval_s * 2)
    finally:
        collector.request_stop()
        await asyncio.wait_for(run, 10)
        ws_server.close()
        http.close()

    root = tmp_path / "raw"
    depth = read_stream(root, "depth", "BTCUSDT")
    assert depth["final_update_id"].to_list() == stream.final_ids  # complete, ordered, deduped
    baselines = read_stream(root, "baselines", "BTCUSDT")
    assert baselines.height == 2
    assert baselines["last_update_id"].to_list() == [stream.final_ids[40], stream.final_ids[150]]
    trades = read_stream(root, "trades", "BTCUSDT")
    assert trades.height >= 10 and set(trades["aggressor"].to_list()) == {"buy", "sell"}
    assert read_stream(root, "snapshots", "BTCUSDT").height >= 1
    assert not list(root.rglob("*.tmp"))
    assert collector.storage.stats()["queue_size"] == 0
