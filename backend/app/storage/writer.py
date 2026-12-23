"""Synchronous, partitioned, atomic Parquet writer.

Layout: ``<root>/<stream>/symbol=<SYM>/date=<YYYY-MM-DD>/hour=<HH>/part-<ms>-<seq>-<id>.parquet``

* Partitioned by exchange *event* time so a file never spans an hour (time rotation).
* Each flush writes ``*.tmp`` then ``os.replace`` -> readers never see partial files.
* Size rotation: the manager flushes when ``flush_rows`` is reached.
* Rows are validated; bad rows are rejected and counted, never written, never silent.

This module does blocking disk I/O. It must only be called from a worker thread
(see ``manager.StorageManager``), never from the WebSocket processing loop.
"""

from __future__ import annotations

import os
import shutil
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import structlog

from app.storage.schemas import STREAMS, StreamSpec

log = structlog.get_logger()

QUARANTINE_DIR = "_quarantine"


def partition_dir(root: Path, stream: str, symbol: str, ts_ms: int) -> Path:
    dt = datetime.fromtimestamp(ts_ms / 1000, tz=UTC)
    return root / stream / f"symbol={symbol}" / f"date={dt:%Y-%m-%d}" / f"hour={dt:%H}"


class ParquetStreamWriter:
    def __init__(
        self,
        root: Path,
        stream: str,
        flush_rows: int = 5000,
        compression: str = "zstd",
    ) -> None:
        self.root = Path(root)
        self.spec: StreamSpec = STREAMS[stream]
        self.flush_rows = flush_rows
        self.compression = compression
        self._required = [f.name for f in self.spec.schema if not f.nullable]
        self._buf: dict[Path, list[dict]] = defaultdict(list)
        self._pending = 0
        self._seq = 0
        self.rows_written = 0
        self.rows_rejected = 0
        self.files_written = 0
        self.bytes_written = 0

    @property
    def pending_rows(self) -> int:
        return self._pending

    @property
    def should_flush(self) -> bool:
        return self._pending >= self.flush_rows

    def add(self, row: dict) -> bool:
        """Buffer one row. Returns False (and counts) if the row is invalid."""
        for name in self._required:
            if row.get(name) is None:
                self._reject(row, f"missing required field {name!r}")
                return False
        try:
            directory = partition_dir(
                self.root, self.spec.name, row["symbol"], self.spec.ts_ms(row)
            )
        except (TypeError, ValueError, OverflowError, OSError) as exc:
            self._reject(row, f"bad timestamp: {exc}")
            return False
        self._buf[directory].append(row)
        self._pending += 1
        return True

    def discard_pending(self) -> int:
        n = self._pending
        self._buf.clear()
        self._pending = 0
        return n

    def flush(self) -> list[Path]:
        """Write every buffered partition. A partition leaves the buffer only after its file
        is safely in place, so if the disk fails half-way a retry writes the remaining
        partitions and never duplicates the ones already written (the error propagates)."""
        written: list[Path] = []
        for directory in list(self._buf):
            rows = self._buf[directory]
            n = len(rows)
            table = self._to_table(rows)
            if table is not None and table.num_rows:
                written.append(self._write_atomic(directory, table))
            self._pending -= n
            del self._buf[directory]
        return written

    # ----------------------------------------------------------------- private

    def _reject(self, row: dict, why: str) -> None:
        self.rows_rejected += 1
        log.warning("row_rejected", stream=self.spec.name, reason=why)

    def _to_table(self, rows: list[dict]) -> pa.Table | None:
        try:
            return pa.Table.from_pylist(rows, schema=self.spec.schema)
        except (pa.ArrowInvalid, pa.ArrowTypeError, TypeError, KeyError):
            good: list[dict] = []
            for r in rows:  # isolate the offending rows instead of losing the whole batch
                try:
                    pa.Table.from_pylist([r], schema=self.spec.schema)
                    good.append(r)
                except (pa.ArrowInvalid, pa.ArrowTypeError, TypeError, KeyError) as exc:
                    self._reject(r, f"schema violation: {exc}")
            rows[:] = good  # a retry after a disk error must not reject (and count) them twice
            if not good:
                return None
            return pa.Table.from_pylist(good, schema=self.spec.schema)

    def _write_atomic(self, directory: Path, table: pa.Table) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        self._seq += 1
        name = f"part-{int(time.time() * 1000)}-{self._seq:06d}-{uuid.uuid4().hex[:8]}.parquet"
        final = directory / name
        tmp = directory / (name + ".tmp")
        pq.write_table(table, tmp, compression=self.compression)
        os.replace(tmp, final)
        size = final.stat().st_size
        self.rows_written += table.num_rows
        self.files_written += 1
        self.bytes_written += size
        return final


# --------------------------------------------------------------------- recovery


@dataclass
class RecoveryReport:
    tmp_removed: int = 0
    corrupt_quarantined: int = 0
    files_ok: int = 0
    problems: list[str] = field(default_factory=list)


def recover(root: Path) -> RecoveryReport:
    """Run at startup: delete half-written ``*.tmp`` files left by a crash and move
    unreadable Parquet files to ``_quarantine`` so readers never trip over them."""
    root = Path(root)
    report = RecoveryReport()
    if not root.exists():
        return report
    for tmp in root.rglob("*.parquet.tmp"):
        tmp.unlink(missing_ok=True)
        report.tmp_removed += 1
    for f in root.rglob("*.parquet"):
        if QUARANTINE_DIR in f.parts:
            continue
        try:
            pq.read_metadata(f)
            report.files_ok += 1
        except (pa.ArrowInvalid, pa.ArrowIOError, OSError) as exc:
            dest = root / QUARANTINE_DIR / f.relative_to(root)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(f), str(dest))
            report.corrupt_quarantined += 1
            report.problems.append(f"{f}: {exc}")
            log.error("corrupt_parquet_quarantined", path=str(f), error=str(exc))
    return report


# -------------------------------------------------------------------- disk guard


class DiskGuard:
    """Refuses writes when the data directory exceeds a size cap or the disk is nearly
    full. It never deletes data; the caller must record the resulting gap."""

    def __init__(
        self,
        root: Path,
        max_bytes: int | None = None,
        min_free_bytes: int = 0,
        refresh_s: float = 30.0,
    ) -> None:
        self.root = Path(root)
        self.max_bytes = max_bytes
        self.min_free_bytes = min_free_bytes
        self.refresh_s = refresh_s
        self._checked_at = 0.0
        self._used = 0
        self.status = "ok"
        self.free_bytes = 0

    @property
    def used_bytes(self) -> int:
        return self._used

    def _dir_size(self) -> int:
        total = 0
        for dirpath, _dirs, files in os.walk(self.root):
            for name in files:
                try:
                    total += os.path.getsize(os.path.join(dirpath, name))
                except OSError:
                    continue
        return total

    def check(self, force: bool = False) -> str:
        now = time.monotonic()
        if force or now - self._checked_at >= self.refresh_s:
            self._checked_at = now
            self.root.mkdir(parents=True, exist_ok=True)
            self._used = self._dir_size()
            self.free_bytes = shutil.disk_usage(self.root).free
            if self.max_bytes is not None and self._used >= self.max_bytes:
                self.status = "max_bytes_exceeded"
            elif self.free_bytes < self.min_free_bytes:
                self.status = "low_free_space"
            else:
                self.status = "ok"
        return self.status
