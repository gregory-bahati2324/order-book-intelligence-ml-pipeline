"""Analytics service: runs the FeatureEngine OUTSIDE the ingestion path.

The ingestion pipeline calls the three ``on_*`` hooks synchronously; each does one
``put_nowait`` of a small immutable item (the book hook copies the top-N levels, a few
microseconds). A separate asyncio task drains the queue, feeds the engine, and publishes
frames at a fixed cadence. Consequences:

* A slow engine, hub or client can never block order book processing.
* If the queue overflows, items are dropped *and counted*, and the engine is reset and
  reloaded from the live book (a gap makes OFI/liquidity diffs meaningless, so we never
  bridge it). Trades are never discarded during that recovery.
* Nothing is published as a valid book unless the synchronizer says SYNCED.

Time base: engine timestamps are exchange milliseconds. Between events the clock is
extrapolated with a monotonic clock so windows keep expiring in a quiet market.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque
from collections.abc import Callable
from typing import Any, Protocol

import structlog

from app.analytics.features import FeatureConfig, FeatureEngine, FeatureSnapshot
from app.analytics.imbalance import Level
from app.api.serializers import (
    analytics_payload,
    book_payload,
    status_payload,
    trade_dict,
)
from app.exchanges.binance.models import AggTrade, DepthEvent, Side
from app.orderbook.engine import OrderBook
from app.orderbook.synchronizer import SyncState

log = structlog.get_logger()


class Publisher(Protocol):
    def publish(self, symbol: str, channel: str, payload: dict[str, Any]) -> None: ...

    def publish_trades(self, symbol: str, trades: list[dict[str, Any]]) -> None: ...


class NullPublisher:
    def publish(self, symbol: str, channel: str, payload: dict[str, Any]) -> None:
        pass

    def publish_trades(self, symbol: str, trades: list[dict[str, Any]]) -> None:
        pass


class AnalyticsService:
    def __init__(
        self,
        symbol: str,
        book_provider: Callable[[], OrderBook | None],
        publisher: Publisher | None = None,
        feature_cfg: FeatureConfig | None = None,
        queue_max: int = 50_000,
        publish_interval_ms: int = 100,
        display_levels: int = 25,
        trade_buffer: int = 500,
        status_interval_s: float = 1.0,
        on_gap: Callable[[str, int], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.symbol = symbol.upper()
        self._book_provider = book_provider
        self._publisher: Publisher = publisher or NullPublisher()
        self.engine = FeatureEngine(feature_cfg or FeatureConfig())
        self._n = max(display_levels, self.engine.book_levels_required)
        self._display = display_levels
        self._queue: asyncio.Queue[tuple] = asyncio.Queue(maxsize=queue_max)
        self._interval_s = publish_interval_ms / 1000
        self._status_interval_s = status_interval_s
        self._clock = clock
        self.sync_state = SyncState.DISCONNECTED
        # consumer-side state
        self._levels: tuple[list[Level], list[Level], int | None] | None = None
        self._last_ts_ms: int | None = None
        self._last_mono = 0.0
        self._new_trades: list[dict[str, Any]] = []
        self._recent_trades: deque[dict[str, Any]] = deque(maxlen=trade_buffer)
        self._seq = {"book": 0, "analytics": 0, "status": 0}
        self._last_status_mono = 0.0
        self._force_reset = False
        self._on_gap = on_gap
        self._dropped_reported = 0
        # outputs / metrics
        self.latest_book: dict[str, Any] | None = None
        self.latest_analytics: dict[str, Any] | None = None
        self.latest_published_ts_ms: int | None = None
        self.dropped = 0
        self.recoveries = 0
        self.processed = 0
        self.publish_count = 0
        self.max_publish_ms = 0.0

    # ------------------------------------------------------- hot-path hooks (sync)

    def on_book_applied(self, ev: DepthEvent, book: OrderBook) -> None:
        self._put(
            (
                "book",
                ev.event_time_ms,
                book.top_bids(self._n),
                book.top_asks(self._n),
                ev.final_update_id,
            )
        )

    def on_trade(self, t: AggTrade) -> None:
        self._put(("trade", t))

    def on_state(self, state: SyncState) -> None:
        self.sync_state = state
        # Publish validity immediately (not on the next tick) so the hub purges any
        # cached/pending book frames the moment the book stops being valid.
        self._emit_status(self._now_ts() or int(time.time() * 1000))
        # Any state change invalidates the engine's notion of "previous book".
        self._put(("reset",))
        if state is SyncState.SYNCED:
            book = self._book_provider()
            if book is not None and book.best_bid and book.best_ask:
                ts = self._last_ts_ms if self._last_ts_ms is not None else int(time.time() * 1000)
                self._put(("book", ts, book.top_bids(self._n), book.top_asks(self._n), None))

    def _put(self, item: tuple) -> None:
        try:
            self._queue.put_nowait(item)
        except asyncio.QueueFull:
            self.dropped += 1
            self._force_reset = True

    # ------------------------------------------------------------------ consumer

    async def run(self) -> None:
        next_pub = self._clock()
        while True:
            timeout = max(0.0, next_pub - self._clock())
            item = None
            if not self._queue.empty():
                item = self._queue.get_nowait()  # never publish ahead of queued input
            else:
                with contextlib.suppress(TimeoutError):
                    item = await asyncio.wait_for(self._queue.get(), timeout)
            if self._force_reset:
                self._recover()
                if item is not None and item[0] != "trade":
                    item = None  # taken before the overflow recovery: stale book/reset item
            if item is not None:
                self._process(item)
                for _ in range(5_000):
                    if self._queue.empty():
                        break
                    self._process(self._queue.get_nowait())
            if self._clock() >= next_pub:
                self._publish()
                next_pub = self._clock() + self._interval_s

    def _recover(self) -> None:
        """Queue overflowed: discard stale book items (keep trades), reset, reload."""
        self._force_reset = False
        self.recoveries += 1
        if self._on_gap is not None:
            self._on_gap(self.symbol, self.dropped - self._dropped_reported)
        self._dropped_reported = self.dropped
        kept: list[tuple] = []
        while not self._queue.empty():
            item = self._queue.get_nowait()
            if item[0] == "trade":
                kept.append(item)
        for item in kept:
            self._queue.put_nowait(item)  # cannot overflow: we just emptied it
        self._reset_engine()
        if self.sync_state is SyncState.SYNCED:
            book = self._book_provider()
            if book is not None and book.best_bid and book.best_ask:
                ts = self._last_ts_ms if self._last_ts_ms is not None else int(time.time() * 1000)
                self._apply_book(ts, book.top_bids(self._n), book.top_asks(self._n), None)
        log.warning("analytics_recovered_from_overflow", symbol=self.symbol, dropped=self.dropped)

    def _reset_engine(self) -> None:
        self.engine.reset_book()
        self._levels = None
        self.latest_book = None
        self.latest_analytics = None

    def _apply_book(self, ts: int, bids: list[Level], asks: list[Level], uid: int | None) -> None:
        if self.engine.on_book(ts, bids, asks):
            self._levels = (bids, asks, uid)
            self._touch(ts)

    def _touch(self, ts: int) -> None:
        if self._last_ts_ms is None or ts >= self._last_ts_ms:
            self._last_ts_ms = ts
            self._last_mono = self._clock()

    def _process(self, item: tuple) -> None:
        self.processed += 1
        kind = item[0]
        if kind == "book":
            _, ts, bids, asks, uid = item
            self._apply_book(ts, bids, asks, uid)
        elif kind == "trade":
            t: AggTrade = item[1]
            self.engine.on_trade(t.trade_time_ms, t.price, t.quantity, t.aggressor is Side.BUY)
            d = trade_dict(t)
            self._new_trades.append(d)
            self._recent_trades.append(d)
            self._touch(t.trade_time_ms)
        elif kind == "reset":
            self._reset_engine()

    def _now_ts(self) -> int | None:
        if self._last_ts_ms is None:
            return None
        return int(self._last_ts_ms + (self._clock() - self._last_mono) * 1000)

    def _publish(self) -> None:
        t0 = time.perf_counter()
        now = self._now_ts()
        if self._new_trades:
            self._publisher.publish_trades(self.symbol, self._new_trades)
            self._new_trades = []
        if now is None:
            self._maybe_status(0)
            return
        self._maybe_status(now)
        if self.sync_state is not SyncState.SYNCED or self._levels is None:
            self.latest_book = self.latest_analytics = None
            return
        snap = self.engine.snapshot(now)
        if snap is None:
            return
        bids, asks, uid = self._levels
        self._seq["book"] += 1
        self._seq["analytics"] += 1
        liq = snap.liquidity
        bw = {w.price for w in liq.bid_walls} if liq else set()
        aw = {w.price for w in liq.ask_walls} if liq else set()
        self.latest_book = book_payload(
            self.symbol, now, self._seq["book"], uid, bids, asks, self._display, bw, aw
        )
        self.latest_analytics = analytics_payload(self.symbol, self._seq["analytics"], snap)
        self.latest_published_ts_ms = now
        self._publisher.publish(self.symbol, "book", self.latest_book)
        self._publisher.publish(self.symbol, "analytics", self.latest_analytics)
        self.publish_count += 1
        self.max_publish_ms = max(self.max_publish_ms, (time.perf_counter() - t0) * 1000)

    def _maybe_status(self, now_ts: int) -> None:
        if self._clock() - self._last_status_mono < self._status_interval_s:
            return
        self._emit_status(now_ts)

    def _emit_status(self, now_ts: int) -> None:
        self._last_status_mono = self._clock()
        self._seq["status"] += 1
        self._publisher.publish(
            self.symbol,
            "status",
            status_payload(
                self.symbol,
                now_ts,
                self._seq["status"],
                self.sync_state.value,
                {"analytics_dropped": self.dropped},
            ),
        )

    # ------------------------------------------------------------------ accessors

    def recent_trades(self, n: int = 100) -> list[dict[str, Any]]:
        return list(self._recent_trades)[-n:]

    def stats(self) -> dict[str, Any]:
        return {
            "queue_size": self._queue.qsize(),
            "dropped": self.dropped,
            "recoveries": self.recoveries,
            "processed": self.processed,
            "publishes": self.publish_count,
            "max_publish_ms": round(self.max_publish_ms, 3),
            "sync_state": self.sync_state.value,
        }

    def latest_snapshot_age_ms(self) -> float | None:
        now = self._now_ts()
        if now is None or self.latest_published_ts_ms is None:
            return None
        return float(now - self.latest_published_ts_ms)


__all__ = ["AnalyticsService", "FeatureSnapshot", "NullPublisher", "Publisher"]
