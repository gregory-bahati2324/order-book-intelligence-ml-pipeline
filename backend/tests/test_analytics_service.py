import asyncio

import pytest

from app.analytics.features import FeatureConfig
from app.exchanges.binance.models import AggTrade, DepthEvent
from app.orderbook.engine import OrderBook
from app.orderbook.synchronizer import SyncState
from app.services.analytics_service import AnalyticsService
from tests.helpers import T0_MS, wait_for


class RecordingPublisher:
    def __init__(self):
        self.frames: list[tuple[str, dict]] = []
        self.trades: list[dict] = []

    def publish(self, symbol, channel, payload):
        self.frames.append((channel, payload))

    def publish_trades(self, symbol, trades):
        self.trades.extend(trades)

    def of(self, channel):
        return [p for c, p in self.frames if c == channel]


def make_book(bid_q=3.0, ask_q=1.0, n=30) -> OrderBook:
    b = OrderBook()
    b.load(
        [(99.75 - 0.5 * i, bid_q) for i in range(n)],
        [(100.25 + 0.5 * i, ask_q) for i in range(n)],
    )
    return b


def ev(uid: int, ts: int) -> DepthEvent:
    return DepthEvent("BTCUSDT", ts, ts, uid, uid, uid - 1, (), ())


def trade(i: int, ts: int, maker: bool, qty: float = 1.0) -> AggTrade:
    return AggTrade("BTCUSDT", i, 100.0, qty, ts, ts, maker)


def make_service(book: OrderBook | None, pub: RecordingPublisher, **kw) -> AnalyticsService:
    return AnalyticsService(
        "BTCUSDT",
        lambda: book,
        publisher=pub,
        publish_interval_ms=20,
        status_interval_s=0.05,
        feature_cfg=FeatureConfig(baseline_min_span_ms=10**9),
        **kw,
    )


async def start(svc):
    return asyncio.create_task(svc.run())


async def stop(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_publishes_book_and_analytics_only_when_synced():
    pub, book = RecordingPublisher(), make_book()
    svc = make_service(book, pub)
    task = await start(svc)
    svc.on_book_applied(ev(1, T0_MS), book)  # events before sync are ignored for publication
    await asyncio.sleep(0.1)
    assert not pub.of("book") and not pub.of("analytics")
    svc.on_state(SyncState.SYNCED)
    await wait_for(lambda: pub.of("analytics"))
    b = pub.of("book")[-1]
    assert b["bids"][0][:3] == [99.75, 3.0, 3.0] and b["asks"][0][:3] == [100.25, 1.0, 1.0]
    assert b["bids"][1][2] == 6.0  # cumulative quantity
    assert len(b["bids"]) == 25  # display depth
    a = pub.of("analytics")[-1]
    assert a["features"]["obi_1"] == pytest.approx(0.5)
    assert a["pressure"]["direction"] == "bullish"
    assert "not a probability" in a["pressure"]["note"]
    assert svc.latest_book["seq"] >= 1 and svc.latest_analytics is not None
    await stop(task)


async def test_state_change_publishes_invalid_status_immediately_and_clears_latest():
    pub, book = RecordingPublisher(), make_book()
    svc = make_service(book, pub)
    task = await start(svc)
    svc.on_state(SyncState.SYNCED)
    await wait_for(lambda: pub.of("analytics"))
    n_status = len(pub.of("status"))
    svc.on_state(SyncState.INVALID)  # called synchronously from the ingestion path
    assert len(pub.of("status")) == n_status + 1  # no waiting for the next tick
    last = pub.of("status")[-1]
    assert last["book_valid"] is False and last["sync_state"] == "invalid"
    await wait_for(lambda: svc.latest_book is None and svc.latest_analytics is None)
    frames_after = len(pub.of("book"))
    await asyncio.sleep(0.1)
    assert len(pub.of("book")) == frames_after  # nothing published while invalid
    await stop(task)


async def test_trades_are_published_and_feed_the_engine():
    pub, book = RecordingPublisher(), make_book()
    svc = make_service(book, pub)
    task = await start(svc)
    svc.on_state(SyncState.SYNCED)
    for i in range(6):
        svc.on_trade(trade(i, T0_MS + i, maker=False))  # aggressive buys
    svc.on_trade(trade(99, T0_MS + 10, maker=True, qty=2.0))  # aggressive sell
    await wait_for(lambda: len(pub.trades) == 7)
    assert pub.trades[0] == {"id": 0, "price": 100.0, "qty": 1.0, "side": "buy", "ts_ms": T0_MS}
    assert pub.trades[-1]["side"] == "sell"
    await wait_for(
        lambda: pub.of("analytics") and pub.of("analytics")[-1]["features"]["cvd"] == 4.0
    )
    assert len(svc.recent_trades(3)) == 3
    await stop(task)


async def test_overflow_is_counted_then_engine_recovers_and_keeps_queued_trades():
    pub, book = RecordingPublisher(), make_book()
    svc = make_service(book, pub, queue_max=10)
    svc.sync_state = SyncState.SYNCED
    for i in range(3):  # trades queued first (before the consumer runs)
        svc.on_trade(trade(i, T0_MS + i, maker=False, qty=2.0))
    for i in range(60):  # book events overflow the queue
        svc.on_book_applied(ev(i + 1, T0_MS + 100 + i), book)
    assert svc.dropped == 60 - 7  # 10 slots: 3 trades + 7 books fit
    task = await start(svc)
    await wait_for(lambda: svc.recoveries >= 1 and pub.of("analytics"))
    assert pub.of("analytics")[0]["features"]["cvd"] == pytest.approx(6.0)  # even the FIRST frame
    assert pub.of("analytics")[-1]["features"]["cvd"] == pytest.approx(6.0)  # trades survived
    assert pub.of("book")  # book reloaded from the live book after the reset
    assert svc.stats()["dropped"] == 53
    await stop(task)


async def test_engine_state_is_reset_across_resync_so_ofi_does_not_bridge_a_gap():
    pub = RecordingPublisher()
    book = make_book(2.0, 2.0)
    svc = make_service(book, pub)
    task = await start(svc)
    svc.on_state(SyncState.SYNCED)
    await wait_for(lambda: pub.of("analytics"))
    svc.on_state(SyncState.INVALID)
    other = make_book(9.0, 1.0)  # a very different book after the resync
    svc._book_provider = lambda: other
    svc.on_state(SyncState.SYNCED)
    await wait_for(
        lambda: pub.of("analytics") and pub.of("analytics")[-1]["features"]["obi_1"] > 0.5
    )
    assert pub.of("analytics")[-1]["features"]["ofi_5000"] == 0.0  # no increment across the gap
    await stop(task)


async def test_status_published_periodically_even_without_data():
    pub = RecordingPublisher()
    svc = make_service(None, pub)
    task = await start(svc)
    svc.on_trade(trade(1, T0_MS, maker=False))
    await wait_for(lambda: len(pub.of("status")) >= 2)
    s = pub.of("status")[-1]
    assert s["book_valid"] is False and s["sync_state"] == "disconnected"
    await stop(task)
