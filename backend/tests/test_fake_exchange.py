"""The simulated exchange must be a *valid* exchange: its update ids must satisfy the same
rules the real synchronizer enforces. Also exercised end to end with the real Collector."""

import asyncio

import orjson
import pytest

from app.config.settings import Settings
from app.exchanges.binance.models import AggTrade, DepthEvent, DepthSnapshot
from app.exchanges.binance.parser import parse_snapshot, parse_stream_message
from app.ingestion.collector import Collector
from app.orderbook.synchronizer import Action, OrderBookSynchronizer, SyncState
from app.storage.reader import read_stream
from tests.helpers import wait_for
from tools.fake_exchange import SimExchange, serve_sim

CLOCK = lambda: 1_700_000_000_000  # noqa: E731


def test_deterministic_for_a_seed():
    def run(seed):
        s = SimExchange(seed=seed, clock_ms=CLOCK)
        return [f for _ in range(150) for _, f in s.step()]

    assert run(5) == run(5)
    assert run(5) != run(6)


def test_stream_obeys_exchange_rules_and_the_real_synchronizer_accepts_it():
    sim = SimExchange(seed=9, clock_ms=CLOCK)
    for _ in range(30):
        sim.step()
    sync = OrderBookSynchronizer("BTCUSDT")
    sync.start()
    events: list[DepthEvent] = []
    trades: list[AggTrade] = []
    first_u = sim.last_u
    snap_raw = None
    for i in range(2500):
        if i == 1200:  # the REST snapshot is taken while events keep flowing
            snap_raw = sim.snapshot(1000)
        for kind, frame in sim.step():
            msg = parse_stream_message(frame)
            (events if kind == "depth" else trades).append(msg)
    # the exchange invariant: pu == previous u, U <= u
    prev = first_u
    for e in events:
        assert e.first_update_id <= e.final_update_id and e.prev_final_update_id == prev
        prev = e.final_update_id
    # synchronizer: buffer all events, snapshot lands in the middle
    snap = parse_snapshot(snap_raw, "BTCUSDT")
    assert isinstance(snap, DepthSnapshot)
    for e in events:
        sync.on_event(e)
    assert sync.on_snapshot(snap) is Action.SYNCED
    assert sync.state is SyncState.SYNCED and sync.resync_count == 0
    book = sync.synced_book()
    assert book.top_bids(50) == sim.book.top_bids(50) and book.top_asks(50) == sim.book.top_asks(50)
    assert trades and all(t.quantity > 0 for t in trades)


def test_market_invariants_over_a_long_run():
    sim = SimExchange(seed=2, clock_ms=CLOCK)
    sides = set()
    for _ in range(5000):
        for kind, frame in sim.step():
            if kind == "trade":
                t = parse_stream_message(frame)
                sides.add(t.aggressor.value)
        bb, ba = sim.book.best_bid, sim.book.best_ask
        assert bb[0] < ba[0] and bb[1] > 0 and ba[1] > 0
        assert ba[0] - bb[0] < 1.0  # spread stays tight (well under 10 ticks of 0.1)
    assert sides == {"buy", "sell"}
    assert sim.book.n_bid_levels > 800 and sim.book.n_ask_levels > 800  # book stays deep


def test_trades_print_at_the_touch_with_correct_aggressor():
    sim = SimExchange(seed=4, clock_ms=CLOCK)
    checked = 0
    for _ in range(600):
        before_bid, before_ask = sim.book.best_bid[0], sim.book.best_ask[0]
        for kind, frame in sim.step():
            if kind != "trade":
                continue
            t = parse_stream_message(frame)
            assert t.price in (before_bid, before_ask, sim.book.best_bid[0], sim.book.best_ask[0])
            checked += 1
    assert checked > 50


async def _run_collector(tmp_path, gap_every, seconds):
    sim = SimExchange(seed=1)
    async with serve_sim(sim, port=0, speed=5.0, gap_every_s=gap_every) as (port, _):
        settings = Settings(
            rest_base_url=f"http://127.0.0.1:{port}",
            ws_base_url=f"ws://127.0.0.1:{port}",
            data_dir=tmp_path,
            storage_min_free_bytes=0,
            storage_flush_interval_s=0.2,
            backoff_initial_s=0.05,
            backoff_max_s=0.1,
            snapshot_interval_s=0.1,
            heatmap_interval_s=0.1,
            heatmap_bucket=1.0,
            heatmap_range_bps=20,
            log_level="WARNING",
        )
        c = Collector(settings, "BTCUSDT", log_metrics=False)
        await c.start()
        try:
            await wait_for(lambda: c.pipeline.manager.state is SyncState.SYNCED, 10)
            await asyncio.sleep(seconds)
            # recovery means: back to a synchronized book within a bounded time. (INVALID and
            # BUFFERING are legitimate transient states while a gap is being repaired.)
            await wait_for(lambda: c.pipeline.manager.state is SyncState.SYNCED, 5)
            c.state_before_stop = c.pipeline.manager.state
            return c, sim
        finally:
            await c.stop()


async def test_collector_syncs_against_the_simulator_without_gaps(tmp_path):
    c, sim = await _run_collector(tmp_path, gap_every=0.0, seconds=2.0)
    m = c.pipeline.metrics()
    assert m["resyncs"] == 0 and m["depth_events"] > 50 and m["parse_errors"] == 0
    depth = read_stream(tmp_path / "raw", "depth", "BTCUSDT")
    assert depth.height >= m["depth_events"] - 1
    heat = read_stream(tmp_path / "raw", "heatmap", "BTCUSDT")
    assert heat.height >= 5
    row = heat.row(0, named=True)
    assert row["bucket"] == 1.0 and row["bid_levels"] and row["ask_levels"]
    assert all(lv["price"] < row["mid_price"] for lv in row["bid_levels"])
    assert all(lv["price"] + 1.0 > row["mid_price"] for lv in row["ask_levels"])


async def test_injected_gaps_are_detected_and_recovered(tmp_path):
    c, _ = await _run_collector(tmp_path, gap_every=0.4, seconds=2.5)
    assert c.pipeline.manager.sync.resync_count >= 2  # the simulator dropped events
    assert c.state_before_stop is SyncState.SYNCED  # it recovered after every injected gap


def test_snapshot_payload_format_matches_the_binance_shape():
    snap = SimExchange(seed=1, clock_ms=CLOCK).snapshot(5)
    assert set(snap) == {"lastUpdateId", "E", "T", "bids", "asks"}
    assert len(snap["bids"]) == 5 and all(isinstance(x, str) for lv in snap["bids"] for x in lv)
    orjson.dumps(snap)
    with pytest.raises(ValueError):
        SimExchange().book.qty_at("left", 1.0)
