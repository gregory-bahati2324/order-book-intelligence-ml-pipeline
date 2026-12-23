"""Live collector: wires REST + WebSocket + order book + storage (+ analytics) together.

Run a standalone capture (no API key needed):

    python -m app.ingestion.collector --symbol BTCUSDT --minutes 5 --data-dir ./data

The same class is embedded by ``app.services.runtime.MarketRuntime`` inside the API
server, where storage is shared between symbols and an AnalyticsService is attached.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
import websockets

from app.config.settings import Settings, get_settings
from app.exchanges.binance.client import BinanceRestClient
from app.exchanges.binance.websocket import StreamRunner, routed_stream_urls
from app.ingestion.pipeline import IngestionPipeline
from app.storage.manager import StorageManager
from app.utils.logging import configure_logging

if TYPE_CHECKING:
    from app.services.analytics_service import AnalyticsService

log = structlog.get_logger()


def build_storage(settings: Settings) -> StorageManager:
    return StorageManager(
        settings.data_dir / "raw",
        queue_max=settings.storage_queue_max,
        flush_rows=settings.storage_flush_rows,
        flush_interval_s=settings.storage_flush_interval_s,
        max_bytes=settings.storage_max_bytes,
        min_free_bytes=settings.storage_min_free_bytes,
    )


class Collector:
    def __init__(
        self,
        settings: Settings,
        symbol: str | None = None,
        storage: StorageManager | None = None,
        analytics: AnalyticsService | None = None,
        log_metrics: bool = True,
        on_heatmap=None,
    ) -> None:
        self.settings = settings
        self.symbol = (symbol or settings.symbols[0]).upper()
        self.rest = BinanceRestClient(settings.rest_base_url)
        self._owns_storage = storage is None
        self.storage = storage or build_storage(settings)
        self.analytics = analytics
        self._log_metrics = log_metrics
        hooks = {}
        if analytics is not None:
            hooks = {
                "on_trade": analytics.on_trade,
                "on_state_change": analytics.on_state,
                "on_book_applied": analytics.on_book_applied,
            }
        self.pipeline = IngestionPipeline(
            exchange=settings.exchange,
            symbol=self.symbol,
            storage=self.storage,
            fetch_snapshot=partial(self.rest.fetch_depth, self.symbol, settings.snapshot_limit),
            store_raw=settings.store_raw_messages,
            snapshot_interval_s=settings.snapshot_interval_s,
            snapshot_levels=settings.snapshot_levels,
            snapshot_retry_s=settings.backoff_initial_s,
            heatmap_interval_s=settings.heatmap_interval_s,
            heatmap_bucket=settings.heatmap_bucket,
            heatmap_range_bps=settings.heatmap_range_bps,
            on_heatmap=on_heatmap,
            **hooks,
        )
        depth_url, trade_url = routed_stream_urls(
            settings.ws_base_url,
            self.symbol,
            settings.depth_speed,
            settings.ws_public_path,
            settings.ws_market_path,
        )
        connect = partial(websockets.connect, ping_interval=20, ping_timeout=20, max_queue=1024)
        common = dict(
            connect=connect,
            on_message=self.pipeline.on_message,
            backoff_initial=settings.backoff_initial_s,
            backoff_max=settings.backoff_max_s,
            idle_timeout_s=settings.ws_idle_timeout_s,
        )
        # Depth (/public) drives order book synchronization; aggTrade (/market) is a separate
        # connection because Binance routes the two stream classes to different endpoints.
        self.runner = StreamRunner(
            depth_url,
            on_connect=self.pipeline.connection_opened,
            on_disconnect=self.pipeline.connection_closed,
            **common,
        )
        self.trade_runner = StreamRunner(
            trade_url,
            on_connect=self.pipeline.trade_connection_opened,
            on_disconnect=self.pipeline.trade_connection_closed,
            **common,
        )
        self._stop_event = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self._started = False

    # --------------------------------------------------------------- lifecycle

    def request_stop(self) -> None:
        self._stop_event.set()

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        if self._owns_storage:
            recovery = await self.storage.start()
            log.info("collector_start", symbol=self.symbol, recovery=vars(recovery))
        self._tasks = [
            asyncio.create_task(self.runner.run(), name=f"ws-{self.symbol}"),
            asyncio.create_task(self.trade_runner.run(), name=f"ws-trades-{self.symbol}"),
            asyncio.create_task(self.pipeline.run_snapshot_sampler(), name=f"snap-{self.symbol}"),
            asyncio.create_task(self.pipeline.run_heatmap_sampler(), name=f"heat-{self.symbol}"),
        ]
        if self._log_metrics:
            self._tasks.append(asyncio.create_task(self._metrics_loop(), name="metrics"))
        if self.analytics is not None:
            self._tasks.append(asyncio.create_task(self.analytics.run(), name=f"an-{self.symbol}"))

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        log.info("collector_stopping", symbol=self.symbol)
        self.runner.stop()
        self.trade_runner.stop()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        self.pipeline.manager.connection_closed()
        if self._owns_storage:
            await self.storage.stop()  # drains the queue and flushes everything
        await self.rest.aclose()
        log.info("collector_stopped", symbol=self.symbol, **self.snapshot_metrics())

    async def run(self, duration_s: float | None = None) -> None:
        await self.start()
        try:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), duration_s)
        finally:
            await self.stop()

    # ----------------------------------------------------------------- metrics

    def snapshot_metrics(self) -> dict:
        return {
            "pipeline": self.pipeline.metrics(),
            "storage": self.storage.stats(),
            "ws_connected": self.runner.connected,
            "ws_reconnects": self.runner.reconnects,
            "trade_ws_connected": self.trade_runner.connected,
            "trade_ws_reconnects": self.trade_runner.reconnects,
            "trades_stalled": self.pipeline.trades_stalled(self.settings.trade_stall_s),
        }

    async def _metrics_loop(self, every_s: float = 10.0) -> None:
        last = 0
        while True:
            await asyncio.sleep(every_s)
            m = self.snapshot_metrics()
            total = m["pipeline"]["messages"]
            log.info("metrics", msg_per_s=round((total - last) / every_s, 1), **m)
            if m["trades_stalled"]:
                log.error(
                    "trade_stream_stalled",
                    symbol=self.symbol,
                    detail="depth is flowing but no aggTrade arrived; check the /market route",
                    trade_ws_connected=m["trade_ws_connected"],
                )
            last = total


async def _amain(args: argparse.Namespace) -> None:
    settings = get_settings()
    if args.data_dir:
        settings = settings.model_copy(update={"data_dir": Path(args.data_dir)})
    configure_logging(settings.log_level)
    collector = Collector(settings, args.symbol)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):  # not available on Windows
            loop.add_signal_handler(sig, collector.request_stop)
    await collector.run(args.minutes * 60 if args.minutes else None)


def main() -> None:
    p = argparse.ArgumentParser(description="Capture Binance USD-M public market data")
    p.add_argument("--symbol", default=None)
    p.add_argument("--minutes", type=float, default=None, help="stop after N minutes")
    p.add_argument("--data-dir", default=None)
    asyncio.run(_amain(p.parse_args()))


if __name__ == "__main__":
    main()
