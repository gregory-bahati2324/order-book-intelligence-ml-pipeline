"""Async glue between the exchange feed and the sans-IO synchronizer.

Guarantees a single in-flight snapshot fetch, retries failed fetches with backoff, and
never blocks event processing on the network call.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import structlog

from app.exchanges.binance.models import DepthEvent, DepthSnapshot
from app.orderbook.engine import OrderBook
from app.orderbook.synchronizer import Action, OrderBookSynchronizer, SyncState

log = structlog.get_logger()


class OrderBookManager:
    def __init__(
        self,
        symbol: str,
        fetch_snapshot: Callable[[], Awaitable[DepthSnapshot]],
        retry_delay_s: float = 1.0,
        max_buffer: int = 100_000,
        on_state_change: Callable[[SyncState], None] = lambda s: None,
        on_applied: Callable[[DepthEvent, OrderBook], None] = lambda e, b: None,
    ) -> None:
        self.sync = OrderBookSynchronizer(symbol, max_buffer)
        self._fetch = fetch_snapshot
        self._retry = retry_delay_s
        self._on_state_change = on_state_change
        self._on_applied = on_applied
        self._task: asyncio.Task[None] | None = None
        self._last_state = self.sync.state

    @property
    def state(self) -> SyncState:
        return self.sync.state

    def synced_book(self) -> OrderBook | None:
        return self.sync.synced_book()

    def connection_opened(self) -> None:
        self._cancel_fetch()
        self._after(self.sync.start())

    def connection_closed(self) -> None:
        self._cancel_fetch()
        self.sync.disconnect()
        self._notify()

    def handle_event(self, ev: DepthEvent) -> None:
        self._after(self.sync.on_event(ev), ev)

    async def aclose(self) -> None:
        self._cancel_fetch()

    # ----------------------------------------------------------------- private

    def _after(self, action: Action, ev: DepthEvent | None = None) -> None:
        if action is Action.NEED_SNAPSHOT and (self._task is None or self._task.done()):
            self._task = asyncio.get_running_loop().create_task(self._fetch_loop())
        if action is Action.APPLIED and ev is not None:
            book = self.sync.synced_book()
            if book is not None:
                self._on_applied(ev, book)
        self._notify()

    def _notify(self) -> None:
        if self.sync.state is not self._last_state:
            self._last_state = self.sync.state
            self._on_state_change(self._last_state)

    def _cancel_fetch(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None

    async def _fetch_loop(self) -> None:
        while self.sync.needs_snapshot:
            try:
                snap = await self._fetch()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("snapshot_failed", error=str(exc))
                await asyncio.sleep(self._retry)
                continue
            action = self.sync.on_snapshot(snap)
            self._notify()
            if action is Action.NEED_SNAPSHOT:
                await asyncio.sleep(self._retry)
                continue
            return
