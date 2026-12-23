"""Regression: aggTrade must be subscribed on Binance USD-M's /market route.

Binance serves ``@depth`` on ``/public`` and ``@aggTrade`` on ``/market``; an unrouted
connection only receives /public streams, so trades vanish silently while depth looks
healthy. These tests use the local simulator, which implements that documented routing.
They prove the collector's wiring offline; they do NOT prove live Binance connectivity.
"""

import asyncio

import pytest
import websockets

from app.config.settings import Settings
from app.exchanges.binance.parser import parse_stream_message
from app.exchanges.binance.websocket import routed_stream_urls, stream_url
from app.ingestion.collector import Collector
from app.orderbook.synchronizer import SyncState
from app.storage.reader import read_stream
from tests.helpers import wait_for
from tools.fake_exchange import SimExchange, deliverable_kinds, serve_sim


def test_routed_urls_split_depth_and_trades_by_binance_route():
    depth, trade = routed_stream_urls("wss://fstream.binance.com/", "BTCUSDT")
    assert depth == "wss://fstream.binance.com/public/stream?streams=btcusdt@depth@100ms"
    assert trade == "wss://fstream.binance.com/market/stream?streams=btcusdt@aggTrade"
    plain = routed_stream_urls("ws://h:1", "ETHUSDT", "250ms", "", "")
    assert plain == ("ws://h:1/stream?streams=ethusdt@depth@250ms",
                     "ws://h:1/stream?streams=ethusdt@aggTrade")


def test_simulator_routing_matches_the_documented_exchange_behaviour():
    legacy = stream_url("ws://h", "BTCUSDT")  # what the collector used to subscribe to
    assert deliverable_kinds(legacy.removeprefix("ws://h")) == {"depth"}  # trades never arrive
    depth, trade = routed_stream_urls("ws://h", "BTCUSDT")
    assert deliverable_kinds(depth.removeprefix("ws://h")) == {"depth"}
    assert deliverable_kinds(trade.removeprefix("ws://h")) == {"trade"}
    assert deliverable_kinds("/market/stream?streams=btcusdt@depth@100ms") == set()  # not routed


async def _frames(url: str, seconds: float) -> list:
    out = []
    async with websockets.connect(url) as ws:
        end = asyncio.get_running_loop().time() + seconds
        while (left := end - asyncio.get_running_loop().time()) > 0:
            try:
                out.append(parse_stream_message(await asyncio.wait_for(ws.recv(), left)))
            except TimeoutError:
                break
    return out


async def test_legacy_url_silently_drops_trades_while_routed_urls_deliver_them():
    async with serve_sim(SimExchange(seed=3), speed=10.0) as (port, _):
        base = f"ws://127.0.0.1:{port}"
        legacy = await _frames(stream_url(base, "BTCUSDT"), 1.0)
        depth_url, trade_url = routed_stream_urls(base, "BTCUSDT")
        depth, trades = await asyncio.gather(_frames(depth_url, 1.0), _frames(trade_url, 1.0))
    assert legacy and all(e.__class__.__name__ == "DepthEvent" for e in legacy)  # no trades
    assert depth and all(e.__class__.__name__ == "DepthEvent" for e in depth)
    assert len(trades) > 5 and all(e.__class__.__name__ == "AggTrade" for e in trades)


def _settings(tmp_path, port, **kw) -> Settings:
    return Settings(
        rest_base_url=f"http://127.0.0.1:{port}",
        ws_base_url=f"ws://127.0.0.1:{port}",
        data_dir=tmp_path,
        storage_min_free_bytes=0,
        storage_flush_interval_s=0.2,
        backoff_initial_s=0.05,
        backoff_max_s=0.1,
        snapshot_interval_s=0.1,
        heatmap_interval_s=0.1,
        log_level="WARNING",
        **kw,
    )


async def test_collector_receives_persists_and_reads_back_every_trade(tmp_path):
    async with serve_sim(SimExchange(seed=1), speed=10.0) as (port, _):
        c = Collector(_settings(tmp_path, port), "BTCUSDT", log_metrics=False)
        await c.start()
        try:
            await wait_for(lambda: c.pipeline.manager.state is SyncState.SYNCED, 10)
            await wait_for(lambda: c.pipeline.trades >= 40, 10)
            assert c.trade_runner.connected and c.runner.connected
            assert not c.pipeline.trades_stalled(30)
        finally:
            await c.stop()
    stats = c.storage.stats()
    n = c.pipeline.trades
    # nothing lost between parser, dispatch, queue, writer and disk, including at shutdown
    assert stats["submitted"]["trades"] == n == stats["rows_written"]["trades"]
    assert stats["dropped_queue_full"] == {} and stats["queue_size"] == 0
    df = read_stream(tmp_path / "raw", "trades", "BTCUSDT")
    assert df.height == n
    ids = df["trade_id"].to_list()
    assert ids == list(range(ids[0], ids[0] + n))  # consecutive: replay's gap check passes
    assert set(df["aggressor"].to_list()) == {"buy", "sell"}
    assert (df["price"] > 0).all() and (df["quantity"] > 0).all()


async def test_missing_trade_route_is_reported_instead_of_silent(tmp_path):
    """An unrouted trade URL (the original defect) yields depth but zero trades; the stall
    detector and metrics must make that visible."""
    async with serve_sim(SimExchange(seed=2), speed=10.0) as (port, _):
        c = Collector(_settings(tmp_path, port, ws_market_path=""), "BTCUSDT", log_metrics=False)
        await c.start()
        try:
            await wait_for(lambda: c.pipeline.depth_events >= 30, 10)
            await asyncio.sleep(0.5)
            assert c.pipeline.trades == 0
            assert c.pipeline.trades_stalled(0.3)
            assert c.snapshot_metrics()["trades_stalled"] is False  # default threshold is 30 s
        finally:
            await c.stop()


def test_trade_stall_logic(monkeypatch):
    from tests.test_trade_dispatch import make_pipeline

    pipe, _ = make_pipeline()
    assert not pipe.trades_stalled(1)  # nothing received yet: not a stall
    now = [100.0]
    monkeypatch.setattr("app.ingestion.pipeline.time.monotonic", lambda: now[0])
    pipe._first_depth_mono = pipe._last_depth_mono = 100.0
    now[0] = 103.0
    pipe._last_depth_mono = 103.0
    assert pipe.trades_stalled(2) and not pipe.trades_stalled(5)
    pipe._last_trade_mono = 103.0
    assert not pipe.trades_stalled(2)
    now[0] = 120.0  # depth is gone too: that is a connectivity problem, not a trade stall
    assert not pipe.trades_stalled(2)


@pytest.mark.parametrize("path", ["", "/public", "/market"])
def test_settings_expose_routes(path):
    assert Settings(ws_market_path=path).ws_market_path == path
