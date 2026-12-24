"""Ingestion pipeline: raw frame -> parse -> (storage queue, order book manager).

Everything on the per-message path is synchronous and cheap: JSON parse, one
non-blocking queue put per stream, and an in-memory book update. No disk, no network,
no analytics, no ML. Raw depth events are persisted *regardless of sync state* so the
research record has no holes even while the live book is resynchronizing.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

import structlog

from app.api.serializers import heatmap_payload
from app.exchanges.binance.models import AggTrade, DepthEvent, DepthSnapshot
from app.exchanges.binance.parser import ParseError, parse_stream_message
from app.orderbook.engine import OrderBook
from app.orderbook.manager import OrderBookManager
from app.orderbook.synchronizer import SyncState
from app.storage.manager import StorageManager
from app.storage.schemas import baseline_row, depth_row, heatmap_row, snapshot_row, trade_row

log = structlog.get_logger()


class IngestionPipeline:
    def __init__(
        self,
        exchange: str,
        symbol: str,
        storage: StorageManager,
        fetch_snapshot: Callable[[], Awaitable[DepthSnapshot]],
        store_raw: bool = False,
        snapshot_interval_s: float = 1.0,
        snapshot_levels: int = 50,
        snapshot_retry_s: float = 1.0,
        heatmap_interval_s: float = 1.0,
        heatmap_bucket: float = 1.0,
        heatmap_range_bps: float = 25.0,
        on_trade: Callable[[AggTrade], None] = lambda t: None,
        on_state_change: Callable[[SyncState], None] = lambda s: None,
        on_book_applied: Callable[[DepthEvent, OrderBook], None] = lambda e, b: None,
        on_heatmap: Callable[[dict], None] | None = None,
    ) -> None:
        self.exchange = exchange
        self.symbol = symbol.upper()
        self.storage = storage
        self._raw_fetch = fetch_snapshot
        self.store_raw = store_raw
        self.snapshot_interval_s = snapshot_interval_s
        self.snapshot_levels = snapshot_levels
        self.heatmap_interval_s = heatmap_interval_s
        self.heatmap_bucket = heatmap_bucket
        self.heatmap_range_bps = heatmap_range_bps
        self._on_heatmap = on_heatmap
        self._heatmap_seq = 0
        # Analytics hooks run on the WebSocket path. A bug in one of them must never look
        # like a transport failure (the runner would drop and reopen the connection).
        self._on_trade = self._isolated("on_trade", on_trade)
        self.manager = OrderBookManager(
            self.symbol,
            self._fetch_and_record,
            retry_delay_s=snapshot_retry_s,
            on_state_change=self._isolated("on_state_change", on_state_change),
            on_applied=self._isolated("on_book_applied", on_book_applied),
        )
        self.tap: Callable | None = None  # optional observer; must not raise
        # metrics
        self.messages = 0
        self.depth_events = 0
        self.trades = 0
        self.parse_errors = 0
        self.foreign_symbol_events = 0
        self.ignored_frames = 0  # valid JSON that is neither depthUpdate nor aggTrade
        self.hook_errors = 0
        self.trade_connections = 0
        self._lat_sum_ns = 0
        self.max_latency_ns = 0
        self._last_parse_error_log = 0.0
        self._last_hook_error_log = 0.0
        self._first_depth_mono: float | None = None
        self._last_depth_mono = 0.0
        self._last_trade_mono: float | None = None

    # ---------------------------------------------------------- feed callbacks

    def connection_opened(self) -> None:
        """The DEPTH connection is up: (re)start order book synchronization."""
        self.manager.connection_opened()

    def connection_closed(self, reason: str = "") -> None:
        self.manager.connection_closed()

    def trade_connection_opened(self) -> None:
        """The aggTrade connection is up. The book is unaffected; trades missed while it was
        down show up as a trade-id gap, which replay turns into a segment boundary."""
        self.trade_connections += 1
        log.info("trade_stream_connected", symbol=self.symbol, connections=self.trade_connections)

    def trade_connection_closed(self, reason: str = "") -> None:
        log.warning("trade_stream_disconnected", symbol=self.symbol, reason=reason)

    def trades_stalled(self, threshold_s: float) -> bool:
        """True when depth keeps flowing but no aggTrade has arrived for ``threshold_s``.

        This is the signature of a wrong/unrouted subscription: the depth stream is healthy
        and the trade stream is silent, with no error anywhere.
        """
        if self._first_depth_mono is None or time.monotonic() - self._last_depth_mono > 5.0:
            return False  # no depth either: that is a connectivity problem, reported elsewhere
        last_trade = self._last_trade_mono
        since = self._first_depth_mono if last_trade is None else last_trade
        return time.monotonic() - since >= threshold_s

    def _isolated(self, name: str, fn: Callable) -> Callable:
        def call(*args):
            try:
                fn(*args)
            except Exception as exc:  # noqa: BLE001 - a hook bug must not kill the feed
                self.hook_errors += 1
                now = time.monotonic()
                if now - self._last_hook_error_log >= 5.0:
                    self._last_hook_error_log = now
                    log.error("hook_failed", hook=name, error=repr(exc))

        return call

    def on_message(self, raw: bytes | str, recv_time_ns: int) -> None:
        """Called by the WebSocket runner for every frame. Must stay fast and must not raise."""
        t0 = time.perf_counter_ns()
        self.messages += 1
        try:
            event = parse_stream_message(raw, recv_time_ns)
        except ParseError as exc:
            self._parse_error(exc, raw)
            return
        if event is None:
            self.ignored_frames += 1
            return
        if event.symbol.upper() != self.symbol:
            self.foreign_symbol_events += 1
            return
        if isinstance(event, DepthEvent):
            self.depth_events += 1
            self._last_depth_mono = time.monotonic()
            if self._first_depth_mono is None:
                self._first_depth_mono = self._last_depth_mono
            raw_text = None
            if self.store_raw:
                raw_text = raw.decode() if isinstance(raw, bytes) else raw
            self.storage.submit("depth", depth_row(event, self.exchange, raw_text))
            self.manager.handle_event(event)
        else:
            self.trades += 1
            self._last_trade_mono = time.monotonic()
            self.storage.submit("trades", trade_row(event, self.exchange))
            self._on_trade(event)
        if self.tap is not None:
            self.tap(event)
        lat = time.perf_counter_ns() - t0
        self._lat_sum_ns += lat
        self.max_latency_ns = max(self.max_latency_ns, lat)

    # -------------------------------------------------------------- snapshots

    async def _fetch_and_record(self) -> DepthSnapshot:
        snap = await self._raw_fetch()
        # Persist the full baseline so any later state can be rebuilt exactly from
        # baseline + raw depth events (see tests/test_pipeline.py::replay).
        self.storage.submit("baselines", baseline_row(snap, self.exchange, time.time_ns()))
        return snap

    async def run_snapshot_sampler(self) -> None:
        """Periodically persist the top-N levels of the *synchronized* book."""
        while True:
            await asyncio.sleep(self.snapshot_interval_s)
            self.sample_snapshot()

    def sample_snapshot(self) -> bool:
        book = self.manager.synced_book()
        if book is None or book.best_bid is None or book.best_ask is None:
            return False
        n = self.snapshot_levels
        row = snapshot_row(
            self.exchange,
            self.symbol,
            time.time_ns(),
            self.manager.sync.last_update_id or 0,
            book.top_bids(n),
            book.top_asks(n),
        )
        return self.storage.submit("snapshots", row)

    async def run_heatmap_sampler(self) -> None:
        while True:
            await asyncio.sleep(self.heatmap_interval_s)
            self.sample_heatmap()

    def sample_heatmap(self) -> bool:
        """Persist price-bucketed displayed liquidity (+/- range_bps) of the synchronized book."""
        book = self.manager.synced_book()
        if book is None or book.mid_price is None:
            return False
        bids, asks = book.bucketed_liquidity(self.heatmap_bucket, self.heatmap_range_bps)
        if not bids and not asks:
            return False
        now_ns = time.time_ns()
        uid = self.manager.sync.last_update_id or 0
        row = heatmap_row(
            self.exchange, self.symbol, now_ns, uid, book.mid_price, self.heatmap_bucket, bids, asks
        )
        if self._on_heatmap is not None:
            self._heatmap_seq += 1
            self._on_heatmap(
                heatmap_payload(
                    self.symbol,
                    now_ns // 1_000_000,
                    self._heatmap_seq,
                    book.mid_price,
                    self.heatmap_bucket,
                    bids,
                    asks,
                )
            )
        return self.storage.submit("heatmap", row)

    # ----------------------------------------------------------------- metrics

    def metrics(self) -> dict:
        n = max(1, self.depth_events + self.trades)
        return {
            "messages": self.messages,
            "depth_events": self.depth_events,
            "trades": self.trades,
            "parse_errors": self.parse_errors,
            "foreign_symbol_events": self.foreign_symbol_events,
            "ignored_frames": self.ignored_frames,
            "hook_errors": self.hook_errors,
            "trade_connections": self.trade_connections,
            "avg_latency_us": round(self._lat_sum_ns / n / 1000, 1),
            "max_latency_us": round(self.max_latency_ns / 1000, 1),
            "sync_state": self.manager.state.value,
            "resyncs": self.manager.sync.resync_count,
            "last_update_id": self.manager.sync.last_update_id,
        }

    def _parse_error(self, exc: ParseError, raw: bytes | str) -> None:
        self.parse_errors += 1
        now = time.monotonic()
        if now - self._last_parse_error_log >= 5.0:  # rate-limit log noise, keep the count
            self._last_parse_error_log = now
            sample = raw[:200] if isinstance(raw, (bytes, str)) else raw
            log.warning("parse_error", error=str(exc), sample=str(sample))
