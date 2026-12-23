"""Async front-end to the Parquet writers.

The hot path calls ``submit`` which is O(1) and never blocks (``put_nowait``). A
background task drains the queue and performs all disk I/O in a worker thread.

Loss policy (explicit, never silent): if the queue is full, or the disk guard is
tripped, rows are *not* written; they are counted per stream and a gap record is
appended to ``<root>/_meta/gaps.jsonl`` so research code can exclude affected windows.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter
from pathlib import Path

import structlog

from app.storage.schemas import STREAMS
from app.storage.writer import DiskGuard, ParquetStreamWriter, RecoveryReport, recover

log = structlog.get_logger()


class StorageManager:
    def __init__(
        self,
        root: Path,
        queue_max: int = 200_000,
        flush_rows: int = 5000,
        flush_interval_s: float = 5.0,
        max_bytes: int | None = None,
        min_free_bytes: int = 0,
        disk_check_s: float = 30.0,
    ) -> None:
        self.root = Path(root)
        self.flush_interval_s = flush_interval_s
        self._queue: asyncio.Queue[tuple[str, dict]] = asyncio.Queue(maxsize=queue_max)
        self._writers = {s: ParquetStreamWriter(self.root, s, flush_rows) for s in STREAMS}
        self._guard = DiskGuard(self.root, max_bytes, min_free_bytes, disk_check_s)
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self._last_flush = time.monotonic()
        self.recovery: RecoveryReport | None = None
        self.submitted: Counter[str] = Counter()
        self.dropped_queue_full: Counter[str] = Counter()
        self.discarded_disk: Counter[str] = Counter()
        self.unknown_stream_rows: Counter[str] = Counter()
        self.ingest_errors: Counter[str] = Counter()
        self.lost_on_shutdown: Counter[str] = Counter()
        self._unreported_drops: Counter[str] = Counter()
        self._drop_window_start_ns = 0
        self._pending_since_ns = 0  # first row buffered since the last flush
        self._extra_gaps: list[dict] = []
        self.flush_failures = 0
        self.last_flush_ms = 0.0
        self.max_flush_ms = 0.0

    # ----------------------------------------------------------------- hot path

    def submit(self, stream: str, row: dict) -> bool:
        try:
            self._queue.put_nowait((stream, row))
        except asyncio.QueueFull:
            if not self._unreported_drops:
                self._drop_window_start_ns = time.time_ns()
            self.dropped_queue_full[stream] += 1
            self._unreported_drops[stream] += 1
            return False
        self.submitted[stream] += 1
        if not self._pending_since_ns:
            self._pending_since_ns = time.time_ns()
        return True

    def record_analytics_gap(self, symbol: str, dropped_items: int) -> None:
        """Remember that the live analytics queue overflowed (O(1); written at next flush).
        Raw streams are unaffected; this only marks live-derived features as unreliable."""
        now = time.time_ns()
        self._extra_gaps.append(
            {
                "window_start_ns": now,
                "window_end_ns": now,
                "source": "analytics",
                "symbol": symbol,
                "lost_rows": {"analytics:items": dropped_items},
            }
        )

    # ---------------------------------------------------------------- lifecycle

    async def start(self) -> RecoveryReport:
        self.root.mkdir(parents=True, exist_ok=True)
        self.recovery = await asyncio.to_thread(recover, self.root)
        if self.recovery.tmp_removed or self.recovery.corrupt_quarantined:
            log.warning(
                "storage_recovery",
                tmp_removed=self.recovery.tmp_removed,
                quarantined=self.recovery.corrupt_quarantined,
            )
        self._stopping = False
        self._task = asyncio.get_running_loop().create_task(self._run())
        return self.recovery

    async def stop(self) -> None:
        """Drain whatever is queued, flush everything, then stop."""
        self._stopping = True
        if self._task is not None:
            await self._task
            self._task = None

    # --------------------------------------------------------------- statistics

    def stats(self) -> dict:
        return {
            "queue_size": self._queue.qsize(),
            "submitted": dict(self.submitted),
            "dropped_queue_full": dict(self.dropped_queue_full),
            "discarded_disk": dict(self.discarded_disk),
            "unknown_stream_rows": dict(self.unknown_stream_rows),
            "ingest_errors": dict(self.ingest_errors),
            "lost_on_shutdown": dict(self.lost_on_shutdown),
            "rows_written": {s: w.rows_written for s, w in self._writers.items()},
            "rows_rejected": {s: w.rows_rejected for s, w in self._writers.items()},
            "files_written": {s: w.files_written for s, w in self._writers.items()},
            "bytes_written": sum(w.bytes_written for w in self._writers.values()),
            "flush_failures": self.flush_failures,
            "disk_status": self._guard.status,
            "disk_used_bytes": self._guard.used_bytes,
            "disk_free_bytes": self._guard.free_bytes,
            "last_flush_ms": round(self.last_flush_ms, 2),
            "max_flush_ms": round(self.max_flush_ms, 2),
        }

    # ----------------------------------------------------------------- internal

    async def _run(self) -> None:
        while True:
            if self._stopping and self._queue.empty():
                break
            try:
                item = await asyncio.wait_for(self._queue.get(), timeout=0.1)
                items = [item]
            except TimeoutError:
                items = []
            for _ in range(20_000):  # drain a burst without yielding per row
                if self._queue.empty():
                    break
                items.append(self._queue.get_nowait())
            if items:
                self._ingest(items)
            due = time.monotonic() - self._last_flush >= self.flush_interval_s
            full = any(w.should_flush for w in self._writers.values())
            if due or full or (self._stopping and self._queue.empty()):
                await self._flush()
        await self._final_flush()

    async def _final_flush(self, attempts: int = 3) -> None:
        """Last flush at shutdown. A transient disk error gets a few retries; rows that still
        cannot be written are counted and recorded as a gap, never dropped silently."""
        for attempt in range(attempts):
            await self._flush()
            if not any(w.pending_rows for w in self._writers.values()):
                return
            await asyncio.sleep(0.1 * (attempt + 1))
        lost: Counter[str] = Counter()
        for stream, w in self._writers.items():
            n = w.discard_pending()
            if n:
                self.lost_on_shutdown[stream] += n
                lost[f"{stream}:shutdown"] += n
        if lost:
            log.error("storage_rows_lost_on_shutdown", lost=dict(lost))
            try:
                await asyncio.to_thread(self._write_gap, lost, self._pending_since_ns)
            except OSError:
                log.exception("storage_gap_record_failed")

    def _ingest(self, items: list[tuple[str, dict]]) -> None:
        for stream, row in items:
            writer = self._writers.get(stream)
            if writer is None:
                # A programming error (unknown stream name) must never kill the writer task
                # and with it every other stream: count it, log it, move on.
                self.unknown_stream_rows[stream] += 1
                log.error("storage_unknown_stream", stream=stream)
                continue
            try:
                writer.add(row)
            except Exception:  # noqa: BLE001 - one bad row must never kill the writer task
                self.ingest_errors[stream] += 1
                log.exception("storage_ingest_failed", stream=stream)

    async def _flush(self) -> None:
        t0 = time.perf_counter()
        # Hand the loop-thread counters to the worker thread by swapping, not sharing.
        drops, start_ns = self._unreported_drops, self._drop_window_start_ns
        pending_since, self._pending_since_ns = self._pending_since_ns, 0
        extra, self._extra_gaps = self._extra_gaps, []
        self._unreported_drops = Counter()
        try:
            await asyncio.to_thread(self._flush_sync, drops, start_ns, pending_since, extra)
        except Exception:
            # Never let a disk error kill the manager. Unwritten rows stay buffered in the
            # writers and are retried; the drop counts and gap records must survive too.
            log.exception("storage_flush_failed")
            self.flush_failures += 1
            if drops:
                if not self._unreported_drops or start_ns < self._drop_window_start_ns:
                    self._drop_window_start_ns = start_ns
                self._unreported_drops.update(drops)
            if pending_since:
                self._pending_since_ns = pending_since
            self._extra_gaps = extra + self._extra_gaps
        self._last_flush = time.monotonic()
        self.last_flush_ms = (time.perf_counter() - t0) * 1000
        self.max_flush_ms = max(self.max_flush_ms, self.last_flush_ms)

    def _flush_sync(
        self,
        drops: Counter[str],
        window_start_ns: int,
        pending_since_ns: int = 0,
        extra: list[dict] | None = None,
    ) -> None:
        lost = Counter(drops)
        start = window_start_ns if drops else 0
        status = self._guard.check()
        if status != "ok":
            for stream, w in self._writers.items():
                n = w.discard_pending()
                if n:
                    self.discarded_disk[stream] += n
                    lost[f"{stream}:disk"] += n
                    # the discarded rows were buffered since pending_since_ns, not "now"
                    if pending_since_ns:
                        start = min(start or pending_since_ns, pending_since_ns)
            log.error("storage_disk_guard_tripped", status=status, used=self._guard.used_bytes)
        else:
            for w in self._writers.values():
                if w.pending_rows:
                    w.flush()
        if lost:
            self._write_gap(lost, start)
        for record in extra or []:
            self._append_gap(record)

    def _write_gap(self, lost: Counter[str], window_start_ns: int) -> None:
        self._append_gap(
            {
                "window_start_ns": window_start_ns or time.time_ns(),
                "window_end_ns": time.time_ns(),
                "lost_rows": dict(lost),
            }
        )

    def _append_gap(self, record: dict) -> None:
        meta = self.root / "_meta"
        meta.mkdir(parents=True, exist_ok=True)
        with open(meta / "gaps.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
