"""Command line of the offline pipeline:  python -m app.ml <command> --help

Runs as its own process, completely separate from the live collector.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import UTC, datetime
from pathlib import Path

import psutil

from app.config.settings import get_settings
from app.ml import inspect_data as insp
from app.ml.config import ConfigError, load_configs, load_impulse_config
from app.ml.dataset import validate_dataset
from app.ml.incremental import (
    IncrementalError,
    load_incremental_config,
    prepare,
    validate_export,
)
from app.ml.pipeline import (
    InsufficientDataError,
    build_from_runs,
    impulse_label_run,
    label_run,
    list_runs,
    replay_symbol,
)

_stop = False


def _request_stop(*_args) -> None:
    global _stop
    if _stop:
        raise KeyboardInterrupt
    _stop = True
    print("stop requested: finishing the current hour (Ctrl+C again to abort)", file=sys.stderr)


def parse_time(text: str | None) -> int | None:
    """ISO date/time (UTC unless an offset is given) or epoch milliseconds."""
    if text is None:
        return None
    if text.isdigit():
        return int(text)
    d = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return int((d if d.tzinfo else d.replace(tzinfo=UTC)).timestamp() * 1000)


def emit(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def log_progress(p: dict) -> None:
    print(json.dumps({"event": "progress", **p}), file=sys.stderr, flush=True)


def _low_priority() -> None:
    try:
        p = psutil.Process()
        p.nice(getattr(psutil, "BELOW_NORMAL_PRIORITY_CLASS", 10))
    except (psutil.Error, OSError):
        pass


def _replay_one(data_dir: str, symbol: str, config: str | None, kw: dict) -> dict:
    rcfg, _, _ = load_configs(Path(config) if config else None)
    return replay_symbol(Path(data_dir), symbol, rcfg, progress=log_progress,
                         should_stop=lambda: _stop, **kw)


def cmd_replay(a) -> int:
    signal.signal(signal.SIGINT, _request_stop)
    _low_priority()
    kw = {
        "start_ms": parse_time(a.start), "end_ms": parse_time(a.end), "force": a.force,
        "resume": not a.no_resume, "speed": a.speed, "batch_rows": a.batch_rows,
    }
    workers = max(1, min(a.workers, len(a.symbols), os.cpu_count() or 1))
    results, failed = [], 0
    if workers == 1:
        for s in a.symbols:
            try:
                results.append(_replay_one(a.data_dir, s, a.config, kw))
            except Exception as exc:  # noqa: BLE001 - report and continue with other symbols
                failed += 1
                results.append({"symbol": s, "status": "failed", "error": str(exc)})
    else:
        with ProcessPoolExecutor(workers) as pool:
            jobs = {pool.submit(_replay_one, a.data_dir, s, a.config, kw): s for s in a.symbols}
            for job in as_completed(jobs):
                try:
                    results.append(job.result())
                except Exception as exc:  # noqa: BLE001
                    failed += 1
                    results.append({"symbol": jobs[job], "status": "failed", "error": str(exc)})
    emit([{k: v for k, v in r.items() if k != "config"} for r in results])
    return 1 if failed else 0


def cmd_inspect(a) -> int:
    raw = Path(a.data_dir) / "raw"
    symbols = a.symbols or insp.symbols_available(raw)
    if not symbols:
        print(f"no captured data found under {raw}", file=sys.stderr)
        return 1
    emit([insp.inspect_symbol(raw, s.upper()) for s in symbols])
    return 0


def cmd_validate_raw(a) -> int:
    raw = Path(a.data_dir) / "raw"
    results = [insp.validate_raw(raw, s.upper(), parse_time(a.start), parse_time(a.end))
               for s in a.symbols]
    emit(results)
    return 0 if all(r["ok"] for r in results) else 1


def cmd_validate_features(a) -> int:
    reports = [insp.feature_null_report(Path(a.data_dir) / "ml", r) for r in a.runs]
    emit(reports)
    return 0 if all(r["ok"] for r in reports) else 1


def cmd_runs(a) -> int:
    emit([{k: r.get(k) for k in ("run_id", "symbol", "status", "start_ms", "end_ms",
                                 "hours_done", "hours_total")}
          for r in list_runs(Path(a.data_dir) / "ml")])
    return 0


def _impulse_config(a):
    """Impulse onset configuration from the config file plus ``--set`` overrides, or None for
    the legacy method. ``--set`` without ``--method impulse_onset`` is an error, not ignored."""
    if a.method != "impulse_onset":
        if a.set:
            raise ConfigError("--set applies to --method impulse_onset only")
        return None
    return load_impulse_config(Path(a.config) if a.config else None, a.set)


def cmd_labels(a) -> int:
    _low_priority()
    ml = Path(a.data_dir) / "ml"
    icfg = _impulse_config(a)
    if icfg is not None:
        emit([impulse_label_run(ml, r, icfg, a.force, log_progress) for r in a.runs])
        return 0
    _, lcfg, _ = load_configs(Path(a.config) if a.config else None)
    emit([label_run(ml, r, lcfg, a.force, log_progress) for r in a.runs])
    return 0


def cmd_build(a) -> int:
    _low_priority()
    _, lcfg, dcfg = load_configs(Path(a.config) if a.config else None)
    icfg = _impulse_config(a)
    try:
        m = build_from_runs(Path(a.data_dir) / "ml", a.runs, lcfg, dcfg, a.force, log_progress,
                            impulse_cfg=icfg)
    except InsufficientDataError as exc:
        print(f"build failed: {exc}", file=sys.stderr)
        return 1
    emit({k: m[k] for k in ("dataset_id", "label_method", "symbols", "input_size",
                            "sequence_length", "rows", "samples", "label_counts", "rejections",
                            "split_boundaries", "warnings")})
    return 0


def cmd_prepare(a) -> int:
    """Process new raw data, grow the accumulated dataset, export both Parquet variants."""
    signal.signal(signal.SIGINT, _request_stop)
    _low_priority()
    cfg_path = Path(a.config) if a.config else None
    rcfg, lcfg, dcfg = load_configs(cfg_path)
    icfg = _impulse_config(a)
    inc = load_incremental_config(cfg_path, {
        "merge_gap_hours": a.merge_gap_hours, "max_unit_hours": a.max_unit_hours,
        "session_gap_ms": a.session_gap_ms, "hash_files": False if a.no_hash else None,
    })
    try:
        result = prepare(
            Path(a.data_dir), a.symbols, rcfg, lcfg, dcfg, icfg, inc, dry_run=a.dry_run,
            force_export=a.force_export, make_zip=a.zip, progress=log_progress,
            should_stop=lambda: _stop,
        )
    except IncrementalError as exc:
        print(f"prepare stopped: {exc}", file=sys.stderr)
        return 1
    emit(result)
    return 0


def cmd_validate_export(a) -> int:
    problems = {v: validate_export(Path(a.dir) / v) for v in ("normalized", "not_normalized")
                if (Path(a.dir) / v).exists()}
    if not problems:  # a single variant directory was given
        problems = {Path(a.dir).name: validate_export(Path(a.dir))}
    emit({"dir": a.dir, "ok": not any(problems.values()), "problems": problems})
    return 1 if any(problems.values()) else 0


def _dataset_dir(a) -> Path:
    return Path(a.data_dir) / "ml" / "sequences" / a.dataset


def cmd_validate_dataset(a) -> int:
    problems = validate_dataset(_dataset_dir(a))
    emit({"dataset": a.dataset, "ok": not problems, "problems": problems})
    return 1 if problems else 0


def cmd_labels_report(a) -> int:
    m = json.loads((_dataset_dir(a) / "manifest.json").read_text(encoding="utf-8"))
    emit(m["label_counts"])
    return 0


def cmd_report(a) -> int:
    report = insp.quality_report(Path(a.data_dir), a.dataset)
    if a.out:
        Path(a.out).write_text(json.dumps(report, indent=2), encoding="utf-8")
    emit(report)
    return 0


def cmd_serve(a) -> int:
    from app.ml.viewer import serve

    serve(Path(a.data_dir), a.host, a.port)
    return 0


def cmd_demo_data(a) -> int:
    from app.ml.viewer import make_demo_data

    emit(make_demo_data(Path(a.data_dir), a.minutes))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m app.ml", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    def add(name: str, func, help_: str) -> argparse.ArgumentParser:
        s = sub.add_parser(name, help=help_)
        s.add_argument("--data-dir", default=str(get_settings().data_dir))
        s.set_defaults(func=func)
        return s

    def ranged(s) -> None:
        s.add_argument("--start", help="UTC ISO time or epoch ms")
        s.add_argument("--end", help="UTC ISO time or epoch ms (exclusive)")

    s = add("inspect", cmd_inspect, "list available captured data")
    s.add_argument("--symbols", nargs="*")
    s = add("validate-raw", cmd_validate_raw, "check raw data continuity and values")
    s.add_argument("--symbols", nargs="+", required=True)
    ranged(s)
    s = add("replay", cmd_replay, "replay history and persist feature snapshots")
    s.add_argument("--symbols", nargs="+", required=True)
    ranged(s)
    s.add_argument("--config")
    s.add_argument("--workers", type=int, default=1, help="max parallel symbols")
    s.add_argument("--batch-rows", type=int, default=50_000)
    s.add_argument("--speed", type=float, help="pace at N x real time (default: maximum)")
    s.add_argument("--force", action="store_true", help="discard and recompute this run")
    s.add_argument("--no-resume", action="store_true", help="ignore a checkpoint")
    s = add("validate-features", cmd_validate_features,
            "audit stored feature partitions for unexplained missing values")
    s.add_argument("--runs", nargs="+", required=True)
    add("runs", cmd_runs, "list replay runs")
    def label_method(s) -> None:
        s.add_argument("--method", choices=("first_passage", "impulse_onset"),
                       default="first_passage",
                       help="first_passage = legacy per-timestamp labels (default); "
                            "impulse_onset = movement-onset labels")
        s.add_argument("--set", action="append", default=[], metavar="NAME=VALUE",
                       help="override one impulse_onset parameter, e.g. onset_multiplier=0.4 "
                            "(repeatable)")

    s = add("labels", cmd_labels, "generate movement labels for replay runs")
    s.add_argument("--runs", nargs="+", required=True)
    s.add_argument("--config")
    s.add_argument("--force", action="store_true")
    label_method(s)
    s = add("build", cmd_build, "build GRU train/validation/test sequences")
    s.add_argument("--runs", nargs="+", required=True)
    s.add_argument("--config")
    s.add_argument("--force", action="store_true")
    label_method(s)
    s = add("prepare", cmd_prepare,
            "incrementally process new raw data and export normalized + not normalized Parquet")
    s.add_argument("--symbols", nargs="+", help="default: every symbol found in the raw data")
    s.add_argument("--config")
    s.add_argument("--dry-run", action="store_true",
                   help="show what would be processed; change nothing")
    s.add_argument("--zip", action="store_true",
                   help="also write one zip per variant (for upload)")
    s.add_argument("--force-export", action="store_true",
                   help="rewrite the export of this dataset id (the old one is kept beside it)")
    s.add_argument("--merge-gap-hours", type=int,
                   help="missing raw hours tolerated inside one unit")
    s.add_argument("--max-unit-hours", type=int,
                   help="longest replay unit in hours (0 = unlimited)")
    s.add_argument("--session-gap-ms", type=int,
                   help="holes longer than this are reported as session gaps")
    s.add_argument("--no-hash", action="store_true",
                   help="fingerprint raw files by size only (faster, weaker change detection)")
    label_method(s)
    add("validate-export", cmd_validate_export, "check an exported Parquet dataset").add_argument(
        "--dir", required=True, help="exports/<dataset_id> (both variants) or one variant folder")
    for name, func, help_ in (
        ("validate-dataset", cmd_validate_dataset, "check integrity and leakage"),
        ("label-distribution", cmd_labels_report, "show label counts"),
    ):
        add(name, func, help_).add_argument("--dataset", required=True)
    s = add("serve", cmd_serve, "read-only server for the label explorer (no capture)")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    s = add("demo-data", cmd_demo_data, "make SYNTHETIC labelled data in an empty directory")
    s.add_argument("--minutes", type=float, default=15.0)
    s = add("report", cmd_report, "data-quality report")
    s.add_argument("--dataset")
    s.add_argument("--out")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)
