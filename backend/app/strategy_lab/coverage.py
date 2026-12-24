"""Coverage and integrity report for stored BTCUSDT streams (reads one hour at a time)."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path

import polars as pl

from app.storage.reader import list_files, validate_files

ID = {"depth": "final_update_id", "trades": "trade_id", "baselines": None}


def coverage(root: Path, symbol: str = "BTCUSDT") -> dict:
    report: dict = {}
    for stream, key in ID.items():
        files = list_files(root, stream, symbol)
        validate_files(stream, files)
        partitions: dict[tuple[str, str], list[Path]] = {}
        for f in files:
            partitions.setdefault((f.parent.parent.name[5:], f.parent.name[5:]), []).append(f)
        r = {"rows": 0, "duplicates": 0, "missing_receive_time": 0, "sequence_gaps": 0,
             "missing_trade_ids": 0, "first_ms": None, "last_ms": None, "missing_hours": []}
        last = previous_hour = None
        for (day, hour), group in sorted(partitions.items()):
            df = pl.read_parquet(group)
            r["rows"] += df.height
            if key:
                unique = df.unique(subset=[key]).sort(key)
                r["duplicates"] += df.height - unique.height
                df = unique
            stamp = int(datetime.fromisoformat(f"{day}T{hour}:00:00").replace(
                tzinfo=UTC).timestamp() // 3600)
            if previous_hour is not None:
                r["missing_hours"] += [
                    datetime.fromtimestamp(h * 3600, UTC).isoformat()
                    for h in range(previous_hour + 1, stamp)]
            previous_hour = stamp
            if df.is_empty():
                continue
            r["missing_receive_time"] += df.filter(pl.col("recv_time_ns") <= 0).height
            times = (df["recv_time_ns"] // 1_000_000 if stream == "baselines"
                     else df["event_time_ms"])
            r["first_ms"] = min(times.min(), r["first_ms"] or times.min())
            r["last_ms"] = max(times.max(), r["last_ms"] or 0)
            for row in df.iter_rows(named=True) if key else ():
                if last is not None and stream == "depth":
                    r["sequence_gaps"] += row["prev_final_update_id"] != last
                elif last is not None and row[key] > last + 1:
                    r["sequence_gaps"] += 1
                    r["missing_trade_ids"] += row[key] - last - 1
                last = row[key]
        report[stream] = r
    book = report["depth"]["rows"] > 0 and report["baselines"]["rows"] > 0
    report["usable"] = {"E001-E004": book, "E005-E009": book and report["trades"]["rows"] > 0}
    return report


def blocks(root: Path, symbol: str = "BTCUSDT", max_gap_ms: int = 60_000) -> list[dict]:
    """Recorded depth intervals, split where nothing arrived for max_gap_ms. Unvalidated."""
    out: list[dict] = []
    files = list_files(root, "depth", symbol)
    for folder in sorted({f.parent for f in files}, key=str):
        times = pl.read_parquet([f for f in files if f.parent == folder],
                                columns=["event_time_ms"])["event_time_ms"].sort()
        for t in times:
            if out and t - out[-1]["end_ms"] <= max_gap_ms:
                out[-1]["end_ms"] = max(out[-1]["end_ms"], t)
            else:
                out.append({"start_ms": t, "end_ms": t})
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", type=Path, default=Path("data"))
    print(json.dumps(coverage(ap.parse_args().data / "raw"), indent=2))
