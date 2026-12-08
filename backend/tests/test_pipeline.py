import asyncio
import random

import orjson
import pytest

from app.exchanges.binance.models import DepthEvent, DepthSnapshot
from app.exchanges.binance.websocket import StreamRunner
from app.ingestion.pipeline import IngestionPipeline
from app.orderbook.synchronizer import Action, OrderBookSynchronizer, SyncState
from app.storage.manager import StorageManager
from app.storage.reader import read_stream
from tests.helpers import T0_MS, depth_frame, make_stream, trade_frame, wait_for


def levels(rows) -> list[tuple[float, float]]:
    return [(r["price"], r["qty"]) for r in rows]


def replay(depth_df, baseline_row) -> OrderBookSynchronizer:
    """Rebuild book state purely from persisted data (baseline + raw diff events)."""
    s = OrderBookSynchronizer("BTCUSDT")
    s.start()
    for r in depth_df.iter_rows(named=True):
        s.on_event(
            DepthEvent(
                r["symbol"],
                r["event_time_ms"],
                r["transaction_time_ms"],
                r["first_update_id"],
                r["final_update_id"],
                r["prev_final_update_id"],
                tuple(levels(r["bids"])),
                tuple(levels(r["asks"])),
                r["recv_time_ns"],
            )
        )
    snap = DepthSnapshot(
        "BTCUSDT",
        baseline_row["last_update_id"],
        0,
        0,
        tuple(levels(baseline_row["bids"])),
        tuple(levels(baseline_row["asks"])),
    )
    assert s.on_snapshot(snap) is Action.SYNCED
    return s


def make_pipeline(tmp_path, fetch, **kw):
    storage = StorageManager(tmp_path, flush_interval_s=60)
    pipe = IngestionPipeline("binance_usdm", "BTCUSDT", storage, fetch, snapshot_retry_s=0.01, **kw)
    return storage, pipe


async def test_full_pipeline_persists_everything_and_replay_matches_live(tmp_path):
    stream = make_stream(200)
    fetches = []

    async def fetch():
        fetches.append(1)
        return stream.snapshots[40]

    storage, pipe = make_pipeline(tmp_path, fetch)
    await storage.start()
    pipe.connection_opened()
    for i, fr in enumerate(stream.frames[:61]):  # events arrive while the snapshot is in flight
        pipe.on_message(fr, 1_000 + i)
    await wait_for(lambda: pipe.manager.state is SyncState.SYNCED)
    for i, fr in enumerate(stream.frames[61:], start=61):
        pipe.on_message(fr, 1_000 + i)
    live = pipe.manager.synced_book()
    assert live is not None
    assert live.top_bids(30) == stream.truth.top_bids(30)
    assert live.top_asks(30) == stream.truth.top_asks(30)
    await storage.stop()

    depth = read_stream(tmp_path, "depth", "BTCUSDT")
    assert depth.height == 200  # nothing lost, including events received before sync
    assert depth["final_update_id"].to_list() == stream.final_ids
    assert depth["recv_time_ns"][0] == 1_000
    baselines = read_stream(tmp_path, "baselines", "BTCUSDT")
    assert baselines.height == 1 and len(fetches) == 1
    assert baselines["last_update_id"][0] == stream.final_ids[40]

    rebuilt = replay(depth, baselines.row(0, named=True)).synced_book()
    assert rebuilt.top_bids(1000) == live.top_bids(1000)
    assert rebuilt.top_asks(1000) == live.top_asks(1000)


async def test_gap_triggers_new_baseline_and_both_recorded(tmp_path):
    stream = make_stream(120)
    snaps = [stream.snapshots[10], stream.snapshots[80]]

    async def fetch():
        return snaps.pop(0)

    storage, pipe = make_pipeline(tmp_path, fetch)
    await storage.start()
    pipe.connection_opened()
    for fr in stream.frames[:21]:
        pipe.on_message(fr, 1)
    await wait_for(lambda: pipe.manager.state is SyncState.SYNCED)
    for fr in stream.frames[21:50]:
        pipe.on_message(fr, 1)
    # events 50..59 never arrive -> gap on frame 60
    for fr in stream.frames[60:90]:
        pipe.on_message(fr, 1)
    await wait_for(lambda: pipe.manager.state is SyncState.SYNCED)
    for fr in stream.frames[90:]:
        pipe.on_message(fr, 1)
    assert pipe.manager.sync.resync_count == 1
    assert pipe.manager.synced_book().top_bids(30) == stream.truth.top_bids(30)
    await storage.stop()

    baselines = read_stream(tmp_path, "baselines", "BTCUSDT")
    assert baselines["last_update_id"].to_list() == [stream.final_ids[10], stream.final_ids[80]]
    depth = read_stream(tmp_path, "depth", "BTCUSDT")
    assert depth.height == 120 - 10  # exactly the frames that were actually received
    # the second baseline + stored events after it reproduce the live book
    after = depth.filter(depth["final_update_id"] >= stream.final_ids[60])
    rebuilt = replay(after, baselines.row(1, named=True)).synced_book()
    assert rebuilt.top_bids(1000) == pipe.manager.synced_book().top_bids(1000)


async def test_trades_bad_frames_and_foreign_symbols(tmp_path):
    async def fetch():
        raise AssertionError("not needed")

    storage, pipe = make_pipeline(tmp_path, fetch)
    await storage.start()
    pipe.on_message(trade_frame(1, 100.0, 0.5, True, T0_MS), 1)  # buyer is maker -> sell
    pipe.on_message(trade_frame(2, 100.5, 0.1, False, T0_MS + 5), 2)  # buy
    pipe.on_message(trade_frame(3, 9.0, 1.0, False, T0_MS, symbol="ETHUSDT"), 3)
    pipe.on_message(b"{not json", 4)
    pipe.on_message(orjson.dumps({"stream": "x", "data": {"e": "aggTrade", "s": "BTCUSDT"}}), 5)
    pipe.on_message(orjson.dumps({"result": None, "id": 1}), 6)  # subscription ack: ignored
    await storage.stop()
    assert pipe.parse_errors == 2 and pipe.foreign_symbol_events == 1 and pipe.trades == 2
    df = read_stream(tmp_path, "trades", "BTCUSDT")
    assert df["trade_id"].to_list() == [1, 2]
    assert df["aggressor"].to_list() == ["sell", "buy"]
    assert pipe.metrics()["parse_errors"] == 2


async def test_store_raw_option_keeps_original_message(tmp_path):
    async def fetch():
        raise AssertionError

    storage, pipe = make_pipeline(tmp_path, fetch, store_raw=True)
    await storage.start()
    frame = depth_frame(5, 6, 4, [(100.0, 1.0)], [(101.0, 1.0)], T0_MS)
    pipe.on_message(frame, 1)
    await storage.stop()
    assert read_stream(tmp_path, "depth", "BTCUSDT")["raw"][0] == frame.decode()


async def test_snapshot_sampler_only_samples_synchronized_book(tmp_path):
    stream = make_stream(60)

    async def fetch():
        return stream.snapshots[5]

    storage, pipe = make_pipeline(tmp_path, fetch, snapshot_levels=5)
    await storage.start()
    assert pipe.sample_snapshot() is False  # nothing synced yet
    pipe.connection_opened()
    for fr in stream.frames[:20]:
        pipe.on_message(fr, 1)
    await wait_for(lambda: pipe.manager.state is SyncState.SYNCED)
    assert pipe.sample_snapshot() is True
    await storage.stop()
    snap = read_stream(tmp_path, "snapshots", "BTCUSDT")
    assert snap.height == 1
    row = snap.row(0, named=True)
    assert len(row["bid_levels"]) == 5 and row["sync_status"] == "synced"
    assert row["mid_price"] == pytest.approx((row["best_bid"] + row["best_ask"]) / 2)
    assert row["spread"] == pytest.approx(row["best_ask"] - row["best_bid"])
    assert row["last_update_id"] == stream.final_ids[19]


async def test_hot_path_never_blocks_when_storage_queue_is_full(tmp_path):
    stream = make_stream(50)

    async def fetch():
        return stream.snapshots[5]

    storage = StorageManager(tmp_path, queue_max=5, flush_interval_s=60)  # not started: full fast
    pipe = IngestionPipeline("binance_usdm", "BTCUSDT", storage, fetch, snapshot_retry_s=0.01)
    pipe.connection_opened()
    for fr in stream.frames:
        pipe.on_message(fr, 1)  # must not raise or block
    await wait_for(lambda: pipe.manager.state is SyncState.SYNCED)
    assert pipe.manager.synced_book() is not None  # order book unaffected by storage trouble
    assert storage.stats()["dropped_queue_full"]["depth"] > 0


async def test_randomized_resilience_pipeline_matches_truth(tmp_path):
    """Random duplicates and out-of-order junk must never leave a wrong synced book."""
    rng = random.Random(99)
    stream = make_stream(300, seed=5)

    async def fetch():
        return stream.snapshots[30]

    storage, pipe = make_pipeline(tmp_path, fetch)
    await storage.start()
    pipe.connection_opened()
    for fr in stream.frames[:50]:
        pipe.on_message(fr, 1)
    await wait_for(lambda: pipe.manager.state is SyncState.SYNCED)
    for i in range(50, 300):
        pipe.on_message(stream.frames[i], 1)
        if rng.random() < 0.2:
            pipe.on_message(stream.frames[i], 1)  # duplicate delivery
    assert pipe.manager.state is SyncState.SYNCED
    assert pipe.manager.synced_book().top_bids(30) == stream.truth.top_bids(30)
    await storage.stop()


# ------------------------------------------------------------ stall detection


class SilentWS:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.Event().wait()  # never yields a message


async def test_stream_runner_reconnects_on_idle_timeout():
    reasons, connects = [], []
    holder = {}

    async def fake_sleep(_d):
        pass

    def connect(url):
        connects.append(url)
        if len(connects) >= 3:
            holder["r"].stop()
            raise ConnectionError("done")
        return SilentWS()

    r = StreamRunner(
        "wss://x",
        connect,
        on_message=lambda raw, ts: None,
        on_disconnect=reasons.append,
        idle_timeout_s=0.05,
        sleep=fake_sleep,
    )
    holder["r"] = r
    await asyncio.wait_for(r.run(), 3)
    assert len(connects) >= 3
    assert reasons and all("no message" in x for x in reasons)
