"""Read persisted streams back as Polars DataFrames.

Reads are tolerant of the realities of continuous capture: duplicated events (restart
overlap, reconnect replays) are removed by exchange identifier, rows are sorted by that
identifier, and every file's schema is validated before use.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import polars as pl
import pyarrow.parquet as pq

from app.storage.schemas import STREAMS
from app.storage.writer import QUARANTINE_DIR


class SchemaMismatchError(ValueError):
    pass


def _hour_bounds_ms(date_dir: str, hour_dir: str) -> tuple[int, int]:
    day = datetime.strptime(date_dir.removeprefix("date="), "%Y-%m-%d").replace(tzinfo=UTC)
    start = day + timedelta(hours=int(hour_dir.removeprefix("hour=")))
    return int(start.timestamp() * 1000), int((start + timedelta(hours=1)).timestamp() * 1000)


def list_files(
    root: Path,
    stream: str,
    symbol: str,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> list[Path]:
    """Parquet files for one stream/symbol overlapping [start_ms, end_ms)."""
    base = Path(root) / stream / f"symbol={symbol}"
    if not base.exists():
        return []
    out: list[Path] = []
    for f in sorted(base.glob("date=*/hour=*/*.parquet")):
        if QUARANTINE_DIR in f.parts:
            continue
        lo, hi = _hour_bounds_ms(f.parent.parent.name, f.parent.name)
        if start_ms is not None and hi <= start_ms:
            continue
        if end_ms is not None and lo >= end_ms:
            continue
        out.append(f)
    return out


def validate_files(stream: str, files: list[Path]) -> None:
    expected = STREAMS[stream].schema
    for f in files:
        actual = pq.read_schema(f)
        if not actual.equals(expected, check_metadata=False):
            raise SchemaMismatchError(f"{f}: schema differs from expected '{stream}' schema")


def read_stream(
    root: Path,
    stream: str,
    symbol: str,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> pl.DataFrame:
    spec = STREAMS[stream]
    files = list_files(root, stream, symbol, start_ms, end_ms)
    if not files:
        return pl.from_arrow(spec.schema.empty_table())  # type: ignore[return-value]
    validate_files(stream, files)
    df = pl.read_parquet(files)
    if start_ms is not None:
        df = df.filter(spec.ts_expr >= start_ms)
    if end_ms is not None:
        df = df.filter(spec.ts_expr < end_ms)
    if spec.dedup_key:
        df = df.unique(subset=[spec.dedup_key], keep="first", maintain_order=True)
    return df.sort(spec.sort_key)


def scan_stream(
    root: Path,
    stream: str,
    symbol: str,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> pl.LazyFrame:
    """Lazy variant of read_stream for aggregations over large ranges (no materialization)."""
    spec = STREAMS[stream]
    files = list_files(root, stream, symbol, start_ms, end_ms)
    if not files:
        return pl.from_arrow(spec.schema.empty_table()).lazy()  # type: ignore[union-attr]
    validate_files(stream, files)
    lf = pl.scan_parquet(files)
    if start_ms is not None:
        lf = lf.filter(spec.ts_expr >= start_ms)
    if end_ms is not None:
        lf = lf.filter(spec.ts_expr < end_ms)
    if spec.dedup_key:
        lf = lf.unique(subset=[spec.dedup_key], keep="first")
    return lf.sort(spec.sort_key)
