"""Read-only inspection and validation of the captured raw data, plus quality reports."""

from __future__ import annotations

import json
import math
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from app.ml.pipeline import list_runs
from app.ml.store import RawSource, read_gap_records

STREAMS = ("depth", "trades", "baselines", "snapshots", "heatmap")


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).isoformat()


def symbols_available(raw_root: Path) -> list[str]:
    return sorted({
        p.name.removeprefix("symbol=")
        for s in STREAMS
        for p in (Path(raw_root) / s).glob("symbol=*")
    })


def inspect_symbol(raw_root: Path, symbol: str) -> dict:
    src = RawSource(raw_root, symbol)
    out: dict = {"symbol": symbol, "streams": {}}
    for stream in STREAMS:
        files = src.files(stream)
        out["streams"][stream] = {
            "files": len(files), "bytes": sum(f.stat().st_size for f in files)
        }
    hours = src.hours()
    out["hours_with_depth_or_trades"] = len(hours)
    out["first_hour"] = iso(hours[0]) if hours else None
    out["last_hour"] = iso(hours[-1]) if hours else None
    return out


def validate_raw(
    raw_root: Path, symbol: str, start_ms: int | None = None, end_ms: int | None = None
) -> dict:
    """Stream the raw data hour by hour and count anomalies (nothing is modified)."""
    src = RawSource(raw_root, symbol)
    c: Counter = Counter()
    last_u: int | None = None
    last_trade: int | None = None
    last_event = {"depth": 0, "trades": 0}
    for hour in src.hours(start_ms, end_ms):
        for ev in sorted(src.read_hour(hour, "depth"), key=lambda e: e.final_update_id):
            c["depth_events"] += 1
            if last_u is not None and ev.final_update_id <= last_u:
                c["depth_duplicates"] += 1
                continue
            if last_u is not None and ev.prev_final_update_id != last_u:
                c["depth_sequence_breaks"] += 1
            last_u = ev.final_update_id
            if ev.event_time_ms < last_event["depth"]:
                c["depth_time_non_monotonic"] += 1
            last_event["depth"] = ev.event_time_ms
            if any(not (math.isfinite(p) and math.isfinite(q) and p > 0 and q >= 0)
                   for side in (ev.bids, ev.asks) for p, q in side):
                c["depth_invalid_values"] += 1
        for t in sorted(src.read_hour(hour, "trades"), key=lambda t: t.trade_id):
            c["trades"] += 1
            if last_trade is not None and t.trade_id <= last_trade:
                c["trade_duplicates"] += 1
                continue
            if last_trade is not None and t.trade_id > last_trade + 1:
                c["trade_id_gaps"] += 1
                c["trades_missing"] += t.trade_id - last_trade - 1
            last_trade = t.trade_id
            if t.event_time_ms < last_event["trades"]:
                c["trade_time_non_monotonic"] += 1
            last_event["trades"] = t.event_time_ms
            if not (t.price > 0 and t.quantity > 0):
                c["trade_invalid_values"] += 1
    for b in src.baselines():
        c["baselines"] += 1
        s = b.snapshot
        if not s.bids or not s.asks:
            c["baselines_empty"] += 1
        elif max(p for p, _ in s.bids) >= min(p for p, _ in s.asks):
            c["baselines_crossed"] += 1
    gaps = read_gap_records(raw_root)
    problems = []
    if not c["depth_events"]:
        problems.append("no depth events captured in the requested range")
    if c["depth_events"] and not c["trades"]:
        problems.append(
            "depth events exist but NO aggregate trades: the aggTrade stream was not captured "
            "(Binance USD-M serves @aggTrade on the /market route); trade features cannot be built"
        )
    if c["depth_events"] and not c["baselines"]:
        problems.append("no order-book baselines: the book cannot be reconstructed")
    for key in ("depth_invalid_values", "baselines_empty", "baselines_crossed",
                "trade_invalid_values"):
        if c[key]:
            problems.append(f"{key}={c[key]}")
    return {
        "symbol": symbol, "counts": dict(c), "storage_gap_records": len(gaps),
        "ok": not problems, "problems": problems,
    }


def feature_null_report(ml_root: Path, run_id: str) -> dict:
    """Null audit of the stored feature partitions of one replay run.

    Counts, per feature, the nulls among WARM rows (where every feature is due). Required
    features must have none; a null there means a measurement that should exist is missing.
    Nulls in non-warm rows are expected (warm-up) and reported separately, never filled.
    """
    import pyarrow.parquet as pq

    from app.ml.feature_schema import REQ
    from app.ml.pipeline import PipelineError, load_manifest, specs_from_manifest
    from app.ml.store import run_dir

    manifest = load_manifest(ml_root, run_id)
    if manifest["status"] != "complete":
        raise PipelineError(f"run {run_id} is {manifest['status']}, not complete")
    specs = specs_from_manifest(manifest)
    base = run_dir(Path(ml_root), "features", manifest["exchange"], manifest["symbol"], run_id)
    cols = ["warm"] + [f"f_{s.name}" for s in specs]
    warm_rows = cold_rows = 0
    nulls_warm: Counter = Counter()
    nulls_cold: Counter = Counter()
    for f in sorted(base.rglob("part.parquet")):
        t = pq.ParquetFile(f).read(columns=cols).to_pydict()
        warm = t["warm"]
        warm_rows += sum(warm)
        cold_rows += len(warm) - sum(warm)
        for s in specs:
            for w, v in zip(warm, t[f"f_{s.name}"], strict=True):
                if v is None:
                    (nulls_warm if w else nulls_cold)[s.name] += 1
    required = {s.name for s in specs if s.missing == REQ}
    bad = sorted(n for n in required if nulls_warm[n])
    problems = [f"required feature {n}: {nulls_warm[n]} null warm rows" for n in bad]
    if not warm_rows:
        problems.append("no warm rows: nothing is usable for training (are trades present?)")
    return {
        "run_id": run_id, "symbol": manifest["symbol"], "warm_rows": warm_rows,
        "non_warm_rows": cold_rows, "ok": not problems, "problems": problems,
        "null_warm_rows": dict(nulls_warm), "null_non_warm_rows": dict(nulls_cold),
        "run_warnings": manifest.get("warnings", []),
    }


def _jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _label_summaries(ml: Path, run_ids: set[str]) -> list[dict]:
    """Per symbol, per horizon label counts and the settings that produced them."""
    out = []
    pattern = "exchange=*/symbol=*/run=*/labels=*/summary.json"
    for p in sorted((ml / "movement_labels").glob(pattern)):
        s = json.loads(p.read_text(encoding="utf-8"))
        if s["run_id"] in run_ids:
            out.append(s)
    return out


def quality_report(data_dir: Path, dataset_id: str | None = None) -> dict:
    data_dir = Path(data_dir)
    ml, raw = data_dir / "ml", data_dir / "raw"
    runs = list_runs(ml)
    dataset = None
    if dataset_id:
        path = ml / "sequences" / dataset_id / "manifest.json"
        dataset = json.loads(path.read_text(encoding="utf-8"))
        wanted = {r["run_id"] for r in dataset["provenance"]["runs"]}
        runs = [r for r in runs if r["run_id"] in wanted]
    totals: Counter = Counter()
    for r in runs:
        totals.update(r.get("stats", {}))
    gaps = read_gap_records(raw)
    lost: Counter = Counter()
    for g in gaps:
        lost.update(g.get("lost_rows", {}))
    report = {
        "runs": [{k: r.get(k) for k in ("run_id", "symbol", "status", "stats")} for r in runs],
        "total_raw_events": totals["depth_events"] + totals["trades"],
        "total_valid_book_seconds": totals["valid_book_ms"] / 1000,
        "total_valid_book_segments": sum(
            v for k, v in totals.items() if k.startswith("segment_end:")),
        "label_generation": _label_summaries(ml, {r["run_id"] for r in runs}),
        "total_feature_observations": totals["observations"],
        "gap_statistics": {
            "storage_gap_records": len(gaps),
            "analytics_queue_gap_records": sum(g.get("source") == "analytics" for g in gaps),
            "lost_rows": dict(lost),
        },
        "replay_failures": _jsonl(ml / "_meta" / "replay_failures.jsonl"),
    }
    if dataset:
        counts = dataset["label_counts"]
        report["dataset"] = {
            "dataset_id": dataset_id,
            "valid_sequences": sum(counts[s]["samples"] for s in counts),
            "rejected_candidates": sum(dataset["rejections"].values()),
            "rejection_reasons": dataset["rejections"],
            "purged_or_embargoed": dataset["split_boundaries"]["purged"],
            "label_counts": counts,
            "missing_feature_fraction": dataset["missing_feature_fraction"],
            "label_config": dataset["label_config"],
            "warnings": dataset["warnings"],
        }
    return report
