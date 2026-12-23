"""MarketRuntime: owns storage, one Collector + AnalyticsService per symbol, and metrics.

The FastAPI lifespan starts/stops it. Failure isolation: each symbol runs its own tasks;
the API stays up (and reports ``degraded``) when exchange connectivity, storage or
analytics have problems.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import dataclass
from typing import Any

import psutil
import structlog

from app.api.websocket.hub import ConnectionHub
from app.config.settings import Settings
from app.ingestion.collector import Collector, build_storage
from app.services.analytics_service import AnalyticsService
from app.storage.supabase_archive import SupabaseParquetArchive

log = structlog.get_logger()


@dataclass
class SymbolRuntime:
    symbol: str
    collector: Collector
    analytics: AnalyticsService
    msg_per_s: float = 0.0
    _last_msgs: int = 0

    @property
    def sync_state(self) -> str:
        return self.collector.pipeline.manager.state.value

    def synced_book(self):
        return self.collector.pipeline.manager.synced_book()


class MarketRuntime:
    def __init__(self, settings: Settings, hub: ConnectionHub) -> None:
        self.settings = settings
        self.hub = hub
        self.storage = build_storage(settings)
        self.archive: SupabaseParquetArchive | None = None
        if settings.supabase_url and settings.supabase_secret_key:
            self.archive = SupabaseParquetArchive(
                settings.data_dir / "raw",
                settings.supabase_url,
                settings.supabase_bucket,
                settings.supabase_secret_key.get_secret_value(),
                interval_s=settings.archive_interval_s,
                min_age_s=settings.archive_min_age_s,
                local_retention_hours=settings.archive_local_retention_hours,
            )
        else:
            log.warning("supabase_archive_disabled", reason="Supabase URL or secret key is missing")
        self.symbols: dict[str, SymbolRuntime] = {}
        self._sampler: asyncio.Task | None = None
        self._started_at = time.time()
        self._proc = psutil.Process()
        self._proc.cpu_percent(interval=None)  # prime the counter
        self.process_stats: dict[str, float] = {"cpu_percent": 0.0, "rss_mb": 0.0}

    async def start(self) -> None:
        s = self.settings
        recovery = await self.storage.start()
        if self.archive is not None:
            await self.archive.start()
        log.info("runtime_start", symbols=s.symbols, recovery=vars(recovery),
                 supabase_archive_enabled=self.archive is not None)
        for sym in s.symbols:
            self.symbols[sym.upper()] = self._build_symbol(sym.upper())
        for sr in self.symbols.values():
            await sr.collector.start()
        self._sampler = asyncio.create_task(self._sample_loop(), name="runtime-sampler")

    def _build_symbol(self, symbol: str) -> SymbolRuntime:
        s = self.settings
        holder: dict[str, Collector] = {}

        def provider():
            c = holder.get("c")
            return c.pipeline.manager.synced_book() if c else None

        analytics = AnalyticsService(
            symbol,
            provider,
            publisher=self.hub,
            queue_max=s.analytics_queue_max,
            publish_interval_ms=s.publish_interval_ms,
            display_levels=s.display_levels,
            trade_buffer=s.trade_buffer,
            on_gap=self.storage.record_analytics_gap,
        )
        collector = Collector(
            s,
            symbol,
            storage=self.storage,
            analytics=analytics,
            log_metrics=False,
            on_heatmap=lambda payload: self.hub.publish_heatmap(symbol, payload),
        )
        holder["c"] = collector
        return SymbolRuntime(symbol, collector, analytics)

    async def stop(self) -> None:
        if self._sampler:
            self._sampler.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sampler
            self._sampler = None
        for sr in self.symbols.values():
            await sr.collector.stop()
        await self.storage.stop()  # flush everything the collectors queued
        if self.archive is not None:
            await self.archive.stop()  # final pass uploads the final atomic Parquet files
        log.info("runtime_stopped")

    def get(self, symbol: str) -> SymbolRuntime | None:
        return self.symbols.get(symbol.upper())

    async def _sample_loop(self, every_s: float = 1.0) -> None:
        while True:
            await asyncio.sleep(every_s)
            for sr in self.symbols.values():
                total = sr.collector.pipeline.messages
                sr.msg_per_s = (total - sr._last_msgs) / every_s
                sr._last_msgs = total
            self.process_stats = {
                "cpu_percent": self._proc.cpu_percent(interval=None),
                "rss_mb": round(self._proc.memory_info().rss / 1e6, 1),
            }

    # ------------------------------------------------------------------ health

    def health(self) -> dict[str, Any]:
        issues: list[str] = []
        symbols: dict[str, Any] = {}
        for sym, sr in self.symbols.items():
            c = sr.collector
            m = c.pipeline.metrics()
            if sr.sync_state != "synced":
                issues.append(f"{sym}: order book {sr.sync_state}")
            if not c.runner.connected:
                issues.append(f"{sym}: exchange websocket disconnected")
            if not c.trade_runner.connected:
                issues.append(f"{sym}: aggTrade websocket disconnected")
            elif c.pipeline.trades_stalled(self.settings.trade_stall_s):
                issues.append(f"{sym}: depth is flowing but no aggTrade has arrived")
            symbols[sym] = {
                "sync_state": sr.sync_state,
                "book_valid": sr.sync_state == "synced",
                "ws_connected": c.runner.connected,
                "ws_reconnects": c.runner.reconnects,
                "trade_ws_connected": c.trade_runner.connected,
                "trade_ws_reconnects": c.trade_runner.reconnects,
                "trades": m["trades"],
                "resyncs": m["resyncs"],
                "last_update_id": m["last_update_id"],
                "msg_per_s": round(sr.msg_per_s, 1),
                "parse_errors": m["parse_errors"],
                "avg_latency_us": m["avg_latency_us"],
                "max_latency_us": m["max_latency_us"],
                "analytics": sr.analytics.stats(),
            }
        storage = self.storage.stats()
        if storage["disk_status"] != "ok":
            issues.append(f"storage: {storage['disk_status']}")
        if any(storage["dropped_queue_full"].values()):
            issues.append("storage: rows dropped (queue full) since start")
        if any(storage["discarded_disk"].values()) or any(storage["lost_on_shutdown"].values()):
            issues.append("storage: rows lost (disk guard or failed flush) since start")
        if storage["flush_failures"] or storage["ingest_errors"]:
            issues.append("storage: flush or ingest errors since start (see logs)")
        return {
            "status": "ok" if not issues else "degraded",
            "issues": issues,
            "time_ms": int(time.time() * 1000),
            "uptime_s": round(time.time() - self._started_at, 1),
            "symbols": symbols,
            "storage": storage,
            "archive": self.archive.stats() if self.archive is not None else {"enabled": False},
            "clients": self.hub.stats(),
            "process": self.process_stats,
        }

    def ready(self) -> bool:
        return bool(self.symbols) and all(sr.sync_state == "synced" for sr in self.symbols.values())
