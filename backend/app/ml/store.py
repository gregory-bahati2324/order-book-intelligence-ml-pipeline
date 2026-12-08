"""Parquet I/O of the offline pipeline. The only ML module that needs PyArrow.

Layout under ``<data>/ml``:
    features/ mid_path/ segments/ movement_labels/ execution_candidates/ execution_outcomes/
        exchange=<E>/symbol=<S>/run=<id>[/labels=<id>]/date=<D>/hour=<H>/part.parquet
    runs/<run_id>.json (manifest), runs/<run_id>.ckpt (resume state)
One file per processed source hour with a fixed name, written atomically: reprocessing
replaces it, so reruns never duplicate rows and tiny-file explosions cannot happen.

Raw capture is only ever READ. Unlike the collector, nothing here runs raw-data recovery
(that would delete a live writer's temporary files).
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from app.exchanges.binance.models import AggTrade, DepthEvent, DepthSnapshot
from app.ml import labels as L
from app.ml.config import SCHEMA_VERSION
from app.ml.feature_schema import FeatureSpec
from app.ml.replay import Baseline, Exclusion, Observation, PathPoint, Segment
from app.storage.reader import list_files, validate_files

HOUR_MS = 3_600_000
VERSION_KEY = "obis_schema_version"


class SchemaVersionError(ValueError):
    pass


def _f(name: str, typ, required: bool = True):
    return pa.field(name, typ, nullable=not required)


def _schema(fields: list) -> pa.Schema:
    return pa.schema(fields).with_metadata({VERSION_KEY: str(SCHEMA_VERSION)})


OBS_FIXED = [
    ("exchange", pa.string()), ("symbol", pa.string()), ("ts_ms", pa.int64()),
    ("segment_id", pa.int64()), ("last_update_id", pa.int64()),
    ("book_event_ms", pa.int64()), ("book_recv_ns", pa.int64()),
    ("book_age_ms", pa.int64()), ("mid", pa.float64()), ("best_bid", pa.float64()),
    ("best_ask", pa.float64()), ("spread_bps", pa.float64()), ("warm", pa.bool_()),
    ("sync_status", pa.string()), ("quality_flags", pa.string()),
    ("feature_version", pa.string()),
]


def feature_schema_pa(specs: list[FeatureSpec]) -> pa.Schema:
    return _schema(
        [_f(n, t) for n, t in OBS_FIXED]
        + [_f(f"f_{s.name}", pa.float64(), False) for s in specs]
    )


PATH_SCHEMA = _schema(
    [_f("segment_id", pa.int64()), _f("ts_ms", pa.int64()), _f("mid", pa.float64())]
)
SEGMENT_SCHEMA = _schema(
    [_f("segment_id", pa.int64()), _f("start_ms", pa.int64()), _f("ready_ms", pa.int64()),
     _f("valid_end_ms", pa.int64()), _f("end_reason", pa.string())]
)
LABEL_SCHEMA = _schema(
    [_f("exchange", pa.string()), _f("symbol", pa.string()), _f("segment_id", pa.int64()),
     _f("decision_ts_ms", pa.int64()), _f("horizon_ms", pa.int64()), _f("label", pa.int8()),
     _f("label_name", pa.string(), False), _f("status", pa.int8()),
     _f("ambiguous", pa.bool_())]
    + [_f(c, pa.float64(), False) for c in L.FLOAT_COLS]
    + [_f(c, pa.int64(), False) for c in L.INT_COLS]
    + [_f("label_config_id", pa.string()), _f("label_version", pa.string())]
)
CANDIDATE_SCHEMA = _schema(
    [_f("candidate_id", pa.string()), _f("replay_run_id", pa.string()),
     _f("symbol", pa.string()), _f("decision_ts_ms", pa.int64()),
     _f("segment_id", pa.int64()), _f("side", pa.string()), _f("limit_price", pa.float64()),
     _f("offset_ticks", pa.int32()), _f("tick_size", pa.float64()),
     _f("quantity", pa.float64()), _f("lifetime_ms", pa.int64()),
     _f("displayed_qty_ahead", pa.float64(), False)]
)
OUTCOME_SCHEMA = _schema(
    [_f("candidate_id", pa.string()), _f("simulator_version", pa.string()),
     _f("fill_status", pa.string()), _f("est_fill_time_ms", pa.int64(), False)]
    + [_f(n, pa.float64(), False) for n in (
        "est_filled_qty", "queue_ahead_low", "queue_ahead_high", "markout_bps_1s",
        "markout_bps_5s", "adverse_selection_bps", "fees_bps", "funding_bps",
        "net_outcome_bps")]
    + [_f("cancel_reason", pa.string()), _f("reprice_count", pa.int32())]
)


def write_table(path: Path, schema: pa.Schema, columns: dict[str, list]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    pq.write_table(pa.Table.from_pydict(columns, schema=schema), tmp, compression="zstd")
    os.replace(tmp, path)


def read_columns(
    path: Path, schema: pa.Schema, columns: list[str] | None = None
) -> dict[str, list]:
    """Read one of OUR files after checking schema version and layout."""
    actual = pq.read_schema(path)
    version = (actual.metadata or {}).get(VERSION_KEY.encode())
    if version != str(SCHEMA_VERSION).encode():
        raise SchemaVersionError(f"{path}: schema version {version!r} != {SCHEMA_VERSION}")
    if not actual.equals(schema, check_metadata=False):
        raise SchemaVersionError(f"{path}: columns differ from the expected schema")
    # ParquetFile, not read_table: the latter may infer extra columns from key=value folders
    return pq.ParquetFile(path).read(columns=columns).to_pydict()


def write_execution_records(path: Path, schema: pa.Schema, records: list[dict]) -> None:
    write_table(path, schema, {n: [r.get(n) for r in records] for n in schema.names})


def hour_dir(ts_ms: int) -> str:
    d = datetime.fromtimestamp(ts_ms / 1000, tz=UTC)
    return f"date={d:%Y-%m-%d}/hour={d:%H}"


def run_dir(ml_root: Path, kind: str, exchange: str, symbol: str, run_id: str) -> Path:
    return Path(ml_root) / kind / f"exchange={exchange}" / f"symbol={symbol}" / f"run={run_id}"


def observation_columns(
    exchange: str, symbol: str, version: str, specs: list[FeatureSpec], obs: list[Observation]
) -> dict[str, list]:
    n = len(obs)
    cols: dict[str, list] = {
        "exchange": [exchange] * n, "symbol": [symbol] * n,
        "sync_status": ["synced"] * n, "feature_version": [version] * n,
        "quality_flags": [o.flags for o in obs],
    }
    for name in ("ts_ms", "segment_id", "last_update_id", "book_event_ms", "book_recv_ns",
                 "book_age_ms", "mid", "best_bid", "best_ask", "spread_bps", "warm"):
        cols[name] = [getattr(o, name) for o in obs]
    for j, s in enumerate(specs):
        cols[f"f_{s.name}"] = [None if math.isnan(o.values[j]) else o.values[j] for o in obs]
    return cols


def path_columns(points: list[PathPoint]) -> dict[str, list]:
    return {n: [getattr(p, n) for p in points] for n in PATH_SCHEMA.names}


def segment_columns(segments: list[Segment]) -> dict[str, list]:
    return {n: [getattr(s, n) for s in segments] for n in SEGMENT_SCHEMA.names}


# --------------------------------------------------------------------- raw source


@dataclass
class HourBatch:
    start_ms: int
    depths: list[DepthEvent]
    trades: list[AggTrade]


def _levels(rows: list[dict]) -> tuple:
    return tuple((r["price"], r["qty"]) for r in rows)


def _rows(files: list[Path], batch_rows: int) -> Iterator[dict]:
    for f in files:
        for batch in pq.ParquetFile(f).iter_batches(batch_size=batch_rows):
            yield from batch.to_pylist()


def file_hour(f: Path) -> int:
    d = datetime.strptime(
        f.parent.parent.name.removeprefix("date=") + f.parent.name.removeprefix("hour="),
        "%Y-%m-%d%H",
    ).replace(tzinfo=UTC)
    return int(d.timestamp() * 1000)


class RawSource:
    """Streams the captured data of one symbol, one exchange-time hour at a time."""

    def __init__(self, raw_root: Path, symbol: str, batch_rows: int = 50_000) -> None:
        self.root, self.symbol, self.batch_rows = Path(raw_root), symbol, batch_rows
        self._files: dict[str, list[Path]] = {}

    def files(self, stream: str) -> list[Path]:
        """Listed once: a job sees a fixed set of files even while capture continues."""
        if stream not in self._files:
            files = list_files(self.root, stream, self.symbol)
            validate_files(stream, files)
            self._files[stream] = files
        return self._files[stream]

    def baselines(self, before_ms: int | None = None) -> list[Baseline]:
        out = []
        for r in _rows(self.files("baselines"), 64):
            if before_ms is not None and r["recv_time_ns"] // 1_000_000 >= before_ms:
                continue
            snap = DepthSnapshot(
                r["symbol"], r["last_update_id"], 0, 0, _levels(r["bids"]), _levels(r["asks"])
            )
            out.append(Baseline(r["recv_time_ns"], snap))
        return sorted(out, key=lambda b: (b.recv_time_ns, b.snapshot.last_update_id))

    def hours(self, start_ms: int | None = None, end_ms: int | None = None) -> list[int]:
        hs = {file_hour(f) for s in ("depth", "trades") for f in self.files(s)}
        return sorted(
            h for h in hs
            if (start_ms is None or h + HOUR_MS > start_ms) and (end_ms is None or h < end_ms)
        )

    def read_hour(self, hour_ms: int, stream: str) -> list:
        files = [f for f in self.files(stream) if file_hour(f) == hour_ms]
        if stream == "depth":
            return [
                DepthEvent(
                    r["symbol"], r["event_time_ms"], r["transaction_time_ms"],
                    r["first_update_id"], r["final_update_id"], r["prev_final_update_id"],
                    _levels(r["bids"]), _levels(r["asks"]), r["recv_time_ns"],
                )
                for r in _rows(files, self.batch_rows)
            ]
        return [
            AggTrade(
                r["symbol"], r["trade_id"], r["price"], r["quantity"], r["trade_time_ms"],
                r["event_time_ms"], r["buyer_is_maker"], r["recv_time_ns"],
            )
            for r in _rows(files, self.batch_rows)
        ]

    def batches(
        self, hours: list[int], carried: list[AggTrade] | None = None
    ) -> Iterator[tuple[HourBatch, list[AggTrade]]]:
        """Yield (batch, trades to carry). Trade files are partitioned by TRADE time but
        replay orders by EVENT time, so trades published after the hour are carried over."""
        carried = list(carried or [])
        for i, h in enumerate(hours):
            end = h + HOUR_MS
            trades = carried + self.read_hour(h, "trades")
            last = i == len(hours) - 1
            now = [t for t in trades if last or t.event_time_ms < end]
            carried = [] if last else [t for t in trades if t.event_time_ms >= end]
            yield HourBatch(h, self.read_hour(h, "depth"), now), carried


def read_gap_records(raw_root: Path) -> list[dict]:
    path = Path(raw_root) / "_meta" / "gaps.jsonl"
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            out.append({"unreadable": line})
    return out


def exclusions_from_gaps(records: list[dict], pad_ms: int) -> list[Exclusion]:
    """Storage-loss windows that affect replay inputs. Records carry no symbol, so they
    apply to every symbol. Times are the collector's local clock, hence the padding."""
    out = []
    for r in records:
        if "unreadable" in r:
            raise ValueError("gaps.jsonl contains an unreadable record; inspect it first")
        keys = {k.split(":")[0] for k, v in r.get("lost_rows", {}).items() if v}
        hit = sorted(keys & {"depth", "trades", "baselines"})
        if hit:
            out.append(Exclusion(
                r["window_start_ns"] // 1_000_000 - pad_ms,
                r["window_end_ns"] // 1_000_000 + pad_ms,
                "storage_loss_" + "_".join(hit),
            ))
    return out


# ------------------------------------------------------------- impulse onset labels (v2)
# Stored beside, never inside, the legacy ``movement_labels``. Two tables per labelled run:
#   impulse_labels/.../labels=<id>/events/<date>/<hour>/part.parquet   candidate movements
#   impulse_labels/.../labels=<id>/samples/<date>/<hour>/part.parquet  labelled decisions
IMPULSE_EVENT_SCHEMA = _schema(
    [_f("exchange", pa.string()), _f("symbol", pa.string()), _f("segment_id", pa.int64()),
     _f("event_id", pa.int64()), _f("direction", pa.int8()), _f("label", pa.int8()),
     _f("label_name", pa.string()), _f("outcome", pa.string()),
     _f("movement_start_ts", pa.int64()), _f("origin_ts", pa.int64()), _f("onset_ts", pa.int64()),
     _f("sharp_ts", pa.int64()), _f("confirmation_ts", pa.int64()), _f("peak_ts", pa.int64()), _f("end_ts", pa.int64()),
     _f("origin_price", pa.float64()), _f("onset_price", pa.float64()),
     _f("sharp_price", pa.float64()), _f("confirm_price", pa.float64()), _f("peak_price", pa.float64()),
     _f("sigma_bps", pa.float64()), _f("onset_bps", pa.float64()),
     _f("sharp_bps", pa.float64()), _f("confirm_bps", pa.float64()), _f("strong_bps", pa.float64()),
     _f("peak_bps", pa.float64()), _f("strength", pa.int8()),
     _f("strength_name", pa.string(), False), _f("duration_ms", pa.int64()),
     _f("time_to_confirm_ms", pa.int64()),
     _f("label_config_id", pa.string()), _f("label_version", pa.string())]
)
IMPULSE_SAMPLE_SCHEMA = _schema(
    [_f("exchange", pa.string()), _f("symbol", pa.string()), _f("segment_id", pa.int64()),
     _f("decision_ts_ms", pa.int64()), _f("label", pa.int8()), _f("label_name", pa.string()),
     _f("role", pa.string()), _f("event_id", pa.int64(), False),
     _f("movement_start_ts", pa.int64(), False), _f("confirmation_ts", pa.int64(), False),
     _f("lead_ms", pa.int64(), False), _f("strength", pa.int8()),
     _f("decision_mid", pa.float64(), False),
     _f("label_config_id", pa.string()), _f("label_version", pa.string())]
)
