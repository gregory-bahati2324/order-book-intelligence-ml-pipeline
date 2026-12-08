"""Order book synchronization state machine for Binance USD-M Futures.

Sans-IO: this class never performs network or disk operations. The caller feeds it
depth events and snapshots and reacts to the returned actions. This makes every
synchronization path deterministic and unit-testable.

Futures diff-depth rules (see the official Binance USD-M Futures docs; verify them
again before deployment):

1. Buffer depth events received over the WebSocket.
2. Fetch a REST snapshot; it carries ``lastUpdateId`` (L).
3. Drop buffered events with ``u < L``.
4. The first applied event must satisfy ``U <= L <= u``. If the earliest remaining
   event has ``U > L`` the snapshot is too old and must be refetched.
5. Every following event must satisfy ``pu == previous event's u``.
   (This is the Futures rule, NOT the Spot ``U == prev_u + 1`` rule.)
6. Any continuity failure invalidates the book: stop publishing, buffer, resnapshot.
"""

from __future__ import annotations

from collections import deque
from enum import StrEnum

from app.exchanges.binance.models import DepthEvent, DepthSnapshot
from app.orderbook.engine import OrderBook


class SyncState(StrEnum):
    DISCONNECTED = "disconnected"
    BUFFERING = "buffering"  # collecting events, snapshot needed
    SYNCING = "syncing"  # snapshot held, waiting for a bridging event
    SYNCED = "synced"
    INVALID = "invalid"  # continuity lost, snapshot needed


class Action(StrEnum):
    NONE = "none"
    NEED_SNAPSHOT = "need_snapshot"  # caller must fetch a REST snapshot
    APPLIED = "applied"  # event applied to a synchronized book
    SYNCED = "synced"  # book just became synchronized


class OrderBookSynchronizer:
    def __init__(self, symbol: str, max_buffer: int = 100_000) -> None:
        self.symbol = symbol
        self._max_buffer = max_buffer
        self._book = OrderBook()
        self._buffer: deque[DepthEvent] = deque()
        self._snapshot: DepthSnapshot | None = None
        self._last_u: int | None = None
        self.state = SyncState.DISCONNECTED
        self.resync_count = 0
        self.last_invalid_reason: str | None = None

    # ------------------------------------------------------------------ public

    @property
    def needs_snapshot(self) -> bool:
        return self.state in (SyncState.BUFFERING, SyncState.INVALID)

    @property
    def last_update_id(self) -> int | None:
        return self._last_u

    def synced_book(self) -> OrderBook | None:
        """The only sanctioned way for consumers to obtain the book."""
        return self._book if self.state is SyncState.SYNCED else None

    def start(self) -> Action:
        """Begin (or restart after a reconnect): buffer events, request a snapshot."""
        self._reset()
        self.state = SyncState.BUFFERING
        return Action.NEED_SNAPSHOT

    def disconnect(self) -> None:
        self._reset()
        self.state = SyncState.DISCONNECTED

    def on_event(self, ev: DepthEvent) -> Action:
        if self.state is SyncState.DISCONNECTED:
            return Action.NONE
        if self.state is SyncState.SYNCED:
            return self._apply_synced(ev)
        self._buffer_event(ev)
        if self.state is SyncState.INVALID:  # buffer overflow forced a restart
            return Action.NEED_SNAPSHOT
        if self.state is SyncState.SYNCING:
            return self._try_bridge()
        return Action.NEED_SNAPSHOT if self.needs_snapshot else Action.NONE

    def on_snapshot(self, snap: DepthSnapshot) -> Action:
        if self.state not in (SyncState.BUFFERING, SyncState.INVALID):
            return Action.NONE  # unsolicited / late snapshot; ignore
        self._snapshot = snap
        self.state = SyncState.SYNCING
        return self._try_bridge()

    # ----------------------------------------------------------------- private

    def _reset(self) -> None:
        self._book.clear()
        self._buffer.clear()
        self._snapshot = None
        self._last_u = None

    def _buffer_event(self, ev: DepthEvent) -> None:
        if len(self._buffer) >= self._max_buffer:
            # Never silently drop events: an overflowing buffer means the snapshot is
            # hopelessly behind, so force a clean restart instead of losing data.
            self._invalidate("buffer overflow while waiting for snapshot")
            return
        self._buffer.append(ev)

    def _invalidate(self, reason: str) -> None:
        self.last_invalid_reason = reason
        self.resync_count += 1
        self._book.clear()
        self._buffer.clear()
        self._snapshot = None
        self._last_u = None
        self.state = SyncState.INVALID

    def _apply_synced(self, ev: DepthEvent) -> Action:
        if ev.final_update_id <= (self._last_u or 0):
            return Action.NONE  # duplicate/stale: already covered by applied state
        if ev.prev_final_update_id != self._last_u:
            self._invalidate(f"sequence gap: pu={ev.prev_final_update_id} != last u={self._last_u}")
            # Keep the offending event: it may be the first event of the new bridge.
            self._buffer.append(ev)
            return Action.NEED_SNAPSHOT
        self._book.apply(ev.bids, ev.asks)
        self._last_u = ev.final_update_id
        return Action.APPLIED

    def _try_bridge(self) -> Action:
        snap = self._snapshot
        assert snap is not None
        last_id = snap.last_update_id

        # Step 3: drop events entirely older than the snapshot.
        while self._buffer and self._buffer[0].final_update_id < last_id:
            self._buffer.popleft()
        if not self._buffer:
            return Action.NONE  # wait for more events

        first = self._buffer[0]
        if first.first_update_id > last_id:
            # Step 4: snapshot predates the whole buffer; it cannot be bridged. This is
            # not a continuity loss: keep the buffered events (a newer snapshot will
            # bridge to them), discard only the stale snapshot, and refetch.
            self.last_invalid_reason = (
                f"snapshot too old: first buffered U={first.first_update_id} > L={last_id}"
            )
            self._snapshot = None
            self.state = SyncState.BUFFERING
            return Action.NEED_SNAPSHOT

        # Candidate bridge found (U <= L <= u): build the book and replay the buffer.
        book_bids, book_asks = snap.bids, snap.asks
        self._book.load(book_bids, book_asks)
        prev_u: int | None = None
        while self._buffer:
            ev = self._buffer.popleft()
            if prev_u is not None and ev.prev_final_update_id != prev_u:
                self._invalidate(
                    f"gap while replaying buffer: pu={ev.prev_final_update_id} != u={prev_u}"
                )
                return Action.NEED_SNAPSHOT
            self._book.apply(ev.bids, ev.asks)
            prev_u = ev.final_update_id

        self._last_u = prev_u
        self._snapshot = None
        self.state = SyncState.SYNCED
        return Action.SYNCED
