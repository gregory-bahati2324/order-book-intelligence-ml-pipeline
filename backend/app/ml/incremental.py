"""Incremental dataset preparation and Parquet export (normalized + not normalized).

Workflow (``python -m app.ml prepare``): new raw files are placed in ``data/raw``; each
run finds the raw HOURS that no active *unit* covers yet, replays them (existing
``replay_symbol``), labels them (existing label code), records them in a ledger, and rebuilds
the accumulated dataset from all active units (existing ``build_from_runs``). The result is
exported as two Parquet datasets that contain identical samples, labels, timestamps and splits.

Concepts
--------
unit      one replay run over a block of consecutive raw hours. Units of a symbol never overlap in
          time. A unit is immutable: nothing is ever rewritten in place.
ledger    ``<data>/ml/accumulated/<pipeline_id>/ledger.json``. Per unit: raw hours, a content
          fingerprint of every hour, status ``active`` or ``superseded``. The pipeline id hashes
          everything that decides what a unit contains (replay configuration, feature/replay code
          fingerprint, label method and configuration), so a configuration change starts a new,
          separate accumulation instead of mixing results.
snapshot  the dataset built from the active units (``sequences/<dataset_id>``, content addressed).
          Adding data creates a NEW snapshot; older snapshots and exports are kept.

Gaps: the replay engine already ends a segment (fresh feature engine, new warm-up) at any
depth-sequence break, trade-id gap, invalid book or recorded storage loss, and the dataset
builder rejects every window that is not one contiguous run of grid steps inside one segment.
Units are therefore independent of each other and no sequence can cross a gap, a segment or a
unit boundary. Nothing is interpolated or filled.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import psutil
import pyarrow as pa
import pyarrow.parquet as pq

from app.ml import labels as L
from app.ml.config import (
    REPLAY_VERSION,
    ConfigError,
    DatasetConfig,
    ImpulseLabelConfig,
    LabelConfig,
    ReplayConfig,
    replay_fingerprint,
    stable_hash,
    to_dict,
)
from app.ml.dataset import SPLITS, SegmentData, normalize, transform, validate_dataset
from app.ml.feature_schema import EXCLUDED, MASK, FeatureSpec
from app.ml.pipeline import (
    InsufficientDataError,
    PipelineError,
    _impulse_labelled_segments,
    _labelled_segments,
    build_from_runs,
    impulse_label_id,
    impulse_label_run,
    label_id,
    label_run,
    load_manifest,
    replay_symbol,
    specs_from_manifest,
)
from app.ml.store import HOUR_MS, RawSource, file_hour

EXPORT_FORMAT = "obis-parquet-1"
LEDGER_VERSION = 1
VARIANTS = ("normalized", "not_normalized")
META_COLUMNS = ("row_id", "ts_ms", "timestamp", "symbol", "segment_id")
Progress = Callable[[dict], None]


class IncrementalError(RuntimeError):
    pass


def _utc(ms: int | None) -> str | None:
    return None if ms is None else datetime.fromtimestamp(ms / 1000, tz=UTC).isoformat()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")
    os.replace(tmp, path)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while block := fh.read(1 << 22):
            h.update(block)
    return h.hexdigest()


# ------------------------------------------------------------------- configuration


@dataclass(frozen=True)
class IncrementalConfig:
    """Settings of the incremental preparation. JSON section ``"incremental"``.

    merge_gap_hours  missing raw hours tolerated INSIDE one replay unit (0 = every missing hour
                     splits units). The replay still ends a segment at every real break, so
                     merging only saves replay start-up, it never bridges a gap.
    max_unit_hours   longest unit in hours (0 = unlimited). Smaller units limit how much is
                     reprocessed when one raw hour changes, but a unit that continues a capture
                     session replays the session from its last baseline again as context.
    hash_files       fingerprint raw files by content (sha256, cached by size and mtime).
                     False uses file size only: faster, but misses edits that keep the size.
    session_gap_ms   a hole between two segments longer than this is reported as a
                     ``session_gap`` (collection pause), shorter ones as ``quality_break``.
                     Reporting only: it never changes which windows are valid.
    row_group_rows   Parquet row-group size.
    """

    merge_gap_hours: int = 0
    max_unit_hours: int = 0
    hash_files: bool = True
    session_gap_ms: int = 300_000
    row_group_rows: int = 131_072

    def __post_init__(self) -> None:
        if self.merge_gap_hours < 0 or self.max_unit_hours < 0:
            raise ConfigError("merge_gap_hours and max_unit_hours must be >= 0")
        if self.session_gap_ms <= 0 or self.row_group_rows <= 0:
            raise ConfigError("session_gap_ms and row_group_rows must be positive")


def load_incremental_config(path: Path | None, overrides: dict | None = None) -> IncrementalConfig:
    section = {}
    if path is not None:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        section = dict(data.get("incremental", {}))
    section.update({k: v for k, v in (overrides or {}).items() if v is not None})
    known = set(IncrementalConfig.__dataclass_fields__)
    if set(section) - known:
        raise ConfigError(f"unknown incremental keys: {sorted(set(section) - known)}")
    return IncrementalConfig(**section)


# -------------------------------------------------------------------------- ledger


def pipeline_id(replay: ReplayConfig, label_part: str, exchange: str) -> str:
    return stable_hash(to_dict(replay), replay_fingerprint(), REPLAY_VERSION, label_part, exchange)


class Ledger:
    """Accumulated-state file. Written atomically; units are only ever added or re-labelled
    ``superseded`` (never deleted), and a history line is appended for every run."""

    def __init__(self, root: Path, pid: str, pipeline: dict, hash_files: bool) -> None:
        self.dir = Path(root) / "accumulated" / pid
        self.path = self.dir / "ledger.json"
        self.cache_path = self.dir / "file_cache.json"
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
            if self.data.get("version") != LEDGER_VERSION:
                raise IncrementalError(f"{self.path}: unsupported ledger version")
            if self.data["hash_files"] != hash_files:
                raise IncrementalError(
                    f"this accumulation was started with hash_files={self.data['hash_files']}; "
                    "use the same setting (fingerprints of the two modes cannot be compared)")
        else:
            self.data = {"version": LEDGER_VERSION, "pipeline_id": pid, "created_utc": _now(),
                         "hash_files": hash_files, "pipeline": pipeline, "units": {}}
        self.cache: dict = (json.loads(self.cache_path.read_text(encoding="utf-8"))
                            if self.cache_path.exists() else {})

    @property
    def units(self) -> dict[str, dict]:
        return self.data["units"]

    def active(self, symbol: str | None = None) -> list[dict]:
        return sorted(
            (u for u in self.units.values()
             if u["status"] == "active" and (symbol is None or u["symbol"] == symbol)),
            key=lambda u: (u["symbol"], u["start_ms"]),
        )

    def save(self) -> None:
        _write_json(self.path, self.data)
        _write_json(self.cache_path, self.cache)

    def log(self, record: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / "history.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"time_utc": _now(), **record}, default=str) + "\n")


class _Lock:
    """One preparation at a time per pipeline directory (stale locks of dead processes expire)."""

    def __init__(self, directory: Path) -> None:
        self.path = Path(directory) / "prepare.lock"

    def __enter__(self) -> _Lock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    pid = int(self.path.read_text() or 0)
                except (OSError, ValueError):
                    pid = 0
                if pid and psutil.pid_exists(pid):
                    raise IncrementalError(f"another preparation is running (pid {pid})") from None
                self.path.unlink(missing_ok=True)
        raise IncrementalError(f"cannot take the lock {self.path}")

    def __exit__(self, *exc) -> None:
        self.path.unlink(missing_ok=True)


# ------------------------------------------------------------------ raw hour scanning


def _file_digest(f: Path, raw: Path, ledger: Ledger, hash_files: bool) -> str:
    st = f.stat()
    if not hash_files:
        return f"size:{st.st_size}"
    key = f.relative_to(raw).as_posix()
    hit = ledger.cache.get(key)
    if hit and hit["size"] == st.st_size and hit["mtime_ns"] == st.st_mtime_ns:
        return hit["sha256"]
    digest = _sha256(f)
    ledger.cache[key] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": digest}
    return digest


def scan_raw_hours(raw: Path, symbol: str, ledger: Ledger, hash_files: bool) -> dict[int, dict]:
    """Raw hours with depth or trade files -> content fingerprint of everything stored for
    that hour (depth, trades, baselines). File names do not matter, only content."""
    src = RawSource(raw, symbol)
    per_hour: dict[int, dict[str, list[str]]] = {}
    for stream in ("depth", "trades", "baselines"):
        for f in src.files(stream):
            per_hour.setdefault(file_hour(f), {}).setdefault(stream, []).append(
                _file_digest(f, raw, ledger, hash_files))
    out = {}
    for h, streams in per_hour.items():
        if "depth" not in streams and "trades" not in streams:
            continue
        fp = stable_hash({s: sorted(v) for s, v in streams.items()}, length=32)
        out[h] = {"fp": fp, "files": sum(len(v) for v in streams.values())}
    return dict(sorted(out.items()))


# ----------------------------------------------------------------------- planning


@dataclass
class PlannedUnit:
    symbol: str
    hours: list[int]
    start_ms: int
    end_ms: int
    context_floor_ms: int | None
    replaces: list[str]

    def describe(self) -> dict:
        return {"symbol": self.symbol, "start": _utc(self.start_ms), "end": _utc(self.end_ms),
                "raw_hours": len(self.hours), "replaces_units": self.replaces,
                "context_floor": _utc(self.context_floor_ms)}


def plan_symbol(
    symbol: str, raw_hours: dict[int, dict], ledger: Ledger, cfg: IncrementalConfig
) -> tuple[list[PlannedUnit], dict]:
    """Which raw hours still have to be processed, grouped into replay units."""
    active = ledger.active(symbol)
    covered = {h: u for u in active for h in u["hours"]}
    warnings: list[str] = []
    changed: dict[str, dict] = {}
    for h, u in covered.items():
        now = raw_hours.get(h)
        if now is not None and now["fp"] != u["hour_fingerprints"][str(h)]:
            changed[u["run_id"]] = u
    dirty: list[dict] = []
    for u in changed.values():
        gone = [h for h in u["hours"] if h not in raw_hours]
        if gone:  # cannot rebuild the unit: keep it as processed, ignore the changed hours
            warnings.append(
                f"{symbol}: raw data of unit {u['run_id']} changed but {len(gone)} of its hours "
                "are no longer in the raw directory; the unit is kept as it was processed")
        else:
            dirty.append(u)
    dirty_hours = {h for u in dirty for h in u["hours"]}
    barrier = {h for h, u in covered.items() if h not in dirty_hours}
    todo = sorted({h for h in raw_hours if h not in covered} | dirty_hours)
    units: list[PlannedUnit] = []
    block: list[int] = []

    def close() -> None:
        if not block:
            return
        start = block[0]
        free = (start - HOUR_MS) not in raw_hours
        replaces = sorted(u["run_id"] for u in dirty if set(u["hours"]) & set(block))
        units.append(PlannedUnit(symbol, list(block), start, block[-1] + HOUR_MS,
                                 start - HOUR_MS if free else None, replaces))
        block.clear()

    for h in todo:
        if block:
            missing = (h - block[-1]) // HOUR_MS - 1
            between = range(block[-1] + HOUR_MS, h, HOUR_MS)
            too_long = cfg.max_unit_hours and len(block) >= cfg.max_unit_hours
            if missing > cfg.merge_gap_hours or any(b in barrier for b in between) or too_long:
                close()
        block.append(h)
    close()
    # an old unit is replaced only when every one of its hours lands in a new unit
    for u in dirty:
        if not set(u["hours"]) <= {h for p in units for h in p.hours}:
            raise IncrementalError(f"internal planning error for unit {u['run_id']}")
    report = {
        "raw_hours": len(raw_hours),
        "hours_already_processed": len(
            [h for h in raw_hours if h in covered and h not in dirty_hours]),
        "hours_to_process": len(todo), "changed_units": [u["run_id"] for u in dirty],
        "warnings": warnings,
    }
    return units, report


# ---------------------------------------------------------------- label dispatch


def _label_part(label_cfg: LabelConfig, impulse_cfg: ImpulseLabelConfig | None) -> str:
    return ("impulse_onset:" + impulse_label_id(impulse_cfg) if impulse_cfg is not None
            else "first_passage:" + label_id(label_cfg))


def _label_unit(ml: Path, run_id: str, label_cfg, impulse_cfg, progress: Progress) -> dict:
    if impulse_cfg is not None:
        return impulse_label_run(ml, run_id, impulse_cfg, progress=progress)
    return label_run(ml, run_id, label_cfg, progress=progress)


# ---------------------------------------------------------------------- prepare


def prepare(
    data_dir: Path,
    symbols: list[str] | None,
    replay_cfg: ReplayConfig,
    label_cfg: LabelConfig,
    dataset_cfg: DatasetConfig,
    impulse_cfg: ImpulseLabelConfig | None = None,
    inc: IncrementalConfig | None = None,
    *,
    exchange: str = "binance_usdm",
    dry_run: bool = False,
    force_export: bool = False,
    make_zip: bool = False,
    progress: Progress = lambda p: None,
    should_stop: Callable[[], bool] = lambda: False,
) -> dict:
    """Process new raw data, rebuild the accumulated dataset and export both Parquet variants."""
    inc = inc or IncrementalConfig()
    data_dir = Path(data_dir)
    raw, ml = data_dir / "raw", data_dir / "ml"
    if symbols is None:
        from app.ml.inspect_data import symbols_available

        symbols = symbols_available(raw)
    symbols = sorted({s.upper() for s in symbols})
    if not symbols:
        raise IncrementalError(f"no captured data found under {raw}")
    label_part = _label_part(label_cfg, impulse_cfg)
    pid = pipeline_id(replay_cfg, label_part, exchange)
    pipeline = {"replay": to_dict(replay_cfg), "label": label_part, "exchange": exchange}
    ledger = Ledger(ml, pid, pipeline, inc.hash_files)
    summary: dict = {"pipeline_id": pid, "symbols": symbols, "dry_run": dry_run,
                     "ledger": str(ledger.path), "new_units": [], "reused_units": [],
                     "superseded_units": [], "symbol_reports": {}}
    with _Lock(ledger.dir):
        plans: dict[str, list[PlannedUnit]] = {}
        scanned: dict[str, dict[int, dict]] = {}
        for s in symbols:
            hours = scanned[s] = scan_raw_hours(raw, s, ledger, inc.hash_files)
            if not hours and not ledger.active(s):
                raise IncrementalError(f"{s}: no depth or trade files under {raw}")
            plans[s], summary["symbol_reports"][s] = plan_symbol(s, hours, ledger, inc)
            summary["symbol_reports"][s]["planned_units"] = [p.describe() for p in plans[s]]
        if dry_run:
            ledger.save()  # only the fingerprint cache changes
            summary["active_units"] = len(ledger.active())
            return summary
        for s in symbols:
            _run_plan(s, plans[s], scanned[s], ledger, ml, data_dir, replay_cfg, label_cfg,
                      impulse_cfg, summary, progress, should_stop)
        active = [u for s in symbols for u in ledger.active(s)]
        if not active:
            raise IncrementalError("no processed data available to build a dataset")
        summary["active_units"] = len(active)
        dataset_id, built = _build_snapshot(ml, active, label_cfg, dataset_cfg, impulse_cfg)
        summary.update(dataset_id=dataset_id, snapshot_newly_built=built)
        exp = export_parquet(ml, dataset_id, active, label_cfg, impulse_cfg, inc, ml / "exports",
                             pid, force=force_export, make_zip=make_zip)
        summary["export"] = {k: exp[k] for k in ("dir", "variants", "samples", "label_counts",
                                                   "warnings") if k in exp}
        _write_json(ml / "exports" / "latest.json", {
            "dataset_id": dataset_id, "pipeline_id": pid, "updated_utc": _now(),
            "dir": str(exp["dir"]), "variants": exp["variants"]})
        ledger.log({k: summary[k] for k in ("new_units", "reused_units", "superseded_units",
                                             "dataset_id", "active_units")})
        ledger.save()
    return summary


def _run_plan(symbol, plan, raw_hours, ledger, ml, data_dir, replay_cfg, label_cfg,
              impulse_cfg, summary, progress, should_stop) -> None:
    committed: list[dict] = []
    for p in plan:
        res = replay_symbol(
            data_dir, symbol, replay_cfg, start_ms=p.start_ms, end_ms=p.end_ms,
            progress=progress, should_stop=should_stop, context_floor_ms=p.context_floor_ms)
        if res["status"] != "complete":
            raise IncrementalError(
                f"{symbol}: replay {res['status']} at hour {res.get('hours_done')}; run the same "
                "command again to continue (finished units are kept)")
        lab = _label_unit(ml, res["run_id"], label_cfg, impulse_cfg, progress)
        committed.append({
            "run_id": res["run_id"], "symbol": symbol, "exchange": res["exchange"],
            "start_ms": p.start_ms, "end_ms": p.end_ms, "hours": p.hours,
            "hour_fingerprints": {str(h): raw_hours[h]["fp"] for h in p.hours},
            "status": "active", "created_utc": _now(), "replaces": p.replaces,
            "context_floor_ms": p.context_floor_ms,
            "hours_replayed": res.get("hours_total"), "reused_replay": bool(res.get("reused")),
            "observations": (res.get("stats") or {}).get("observations"),
            "output_digest": res.get("output_digest"),
            "label_config_id": lab.get("label_config_id"),
            "segments_labelled": lab.get("segments"),
        })
    # commit all units of the symbol and the supersession of replaced units together
    for u in committed:
        before = ledger.units.get(u["run_id"])
        ledger.units[u["run_id"]] = {**u, "first_created_utc": (before or {}).get("created_utc")}
        summary["reused_units" if (before and before["status"] == "active") else "new_units"
                ].append({"run_id": u["run_id"], "symbol": symbol, "start": _utc(u["start_ms"]),
                          "end": _utc(u["end_ms"]), "raw_hours": len(u["hours"]),
                          "hours_replayed": u["hours_replayed"]})
    new_ids = {u["run_id"] for u in committed}
    for u in committed:
        for old in u["replaces"]:
            known = ledger.units.get(old)
            if known and old not in new_ids and known["status"] == "active":
                known.update(status="superseded", superseded_utc=_now(),
                             superseded_by=sorted(new_ids))
                summary["superseded_units"].append(old)
    ledger.save()


def _build_snapshot(ml, active, label_cfg, dataset_cfg, impulse_cfg) -> tuple[str, bool]:
    run_ids = [u["run_id"] for u in active]
    before = {p.name for p in (ml / "sequences").glob("*") if p.is_dir()} \
        if (ml / "sequences").exists() else set()
    try:
        m = build_from_runs(ml, run_ids, label_cfg, dataset_cfg, impulse_cfg=impulse_cfg)
    except InsufficientDataError as exc:
        raise IncrementalError(str(exc)) from exc
    built = m["dataset_id"] not in before
    if built:
        problems = validate_dataset(ml / "sequences" / m["dataset_id"])
        if problems:
            raise IncrementalError(f"dataset {m['dataset_id']} failed validation: {problems}")
    return m["dataset_id"], built


# ---------------------------------------------------------------------- export


def _ordered_manifests(ml: Path, run_ids: list[str]) -> list[dict]:
    ms = [load_manifest(ml, r) for r in run_ids]
    ms.sort(key=lambda m: (m["symbol"], m["start_ms"] or 0))  # the order build_from_runs uses
    return ms


def raw_feature_segments(
    ml: Path, run_ids: list[str], label_cfg, impulse_cfg
) -> Iterator[SegmentData]:
    """The same segments, in the same order and with the same ids as the dataset build, so
    their raw (untransformed) feature values line up with the rows of ``features.npy``."""
    labelled, build_cfg = ((_impulse_labelled_segments, impulse_cfg) if impulse_cfg is not None
                           else (_labelled_segments, label_cfg))
    for k, m in enumerate(_ordered_manifests(ml, run_ids)):
        for seg in labelled(ml, m["run_id"], build_cfg):
            seg.segment_id += k * 10**9
            yield seg


def raw_matrix(X: np.ndarray, specs: list[FeatureSpec]) -> np.ndarray:
    """Dataset B columns: the engineered values untouched (no transform, no scaling, no clip);
    a missing value is 0 and its ``<name>__valid`` column is 0 (same convention as dataset A)."""
    masks = [(~np.isnan(X[:, j])).astype(np.float64) for j, s in enumerate(specs)
             if s.missing == MASK]
    vals = np.nan_to_num(np.asarray(X, np.float64), nan=0.0)
    return np.column_stack([vals, *masks]) if masks else vals


def _obs_schema(names: list[str], meta: dict[str, str]) -> pa.Schema:
    clash = set(names) & set(META_COLUMNS)
    if clash:
        raise IncrementalError(f"feature names collide with metadata columns: {sorted(clash)}")
    fields = [pa.field("row_id", pa.int64()), pa.field("ts_ms", pa.int64()),
              pa.field("timestamp", pa.timestamp("ms", tz="UTC")), pa.field("symbol", pa.string()),
              pa.field("segment_id", pa.int64())]
    fields += [pa.field(n, pa.float32()) for n in names]
    return pa.schema(fields, metadata=meta)


def _obs_table(schema, start, ts, sym_ids, symbols, seg, block) -> pa.Table:
    n = len(ts)
    names = pa.DictionaryArray.from_arrays(
        pa.array(sym_ids.astype(np.int32)), pa.array(symbols)).cast(pa.string())
    arrays = [pa.array(np.arange(start, start + n, dtype=np.int64)), pa.array(ts),
              pa.array(ts, type=pa.timestamp("ms", tz="UTC")), names, pa.array(seg)]
    block = np.asarray(block, np.float32)
    arrays += [pa.array(np.ascontiguousarray(block[:, j])) for j in range(block.shape[1])]
    return pa.Table.from_arrays(arrays, schema=schema)


def _segment_table(rows: dict, symbols: list[str], samples: dict, runs: list[dict],
                   cadence: int, session_gap_ms: int) -> tuple[dict, dict]:
    """One row per segment of the dataset, with the hole before it. Returns (columns, summary)."""
    ts, sym, seg = rows["ts_ms"], rows["symbol_id"], rows["segment_id"]
    n = len(ts)
    cuts = np.flatnonzero(np.diff(seg) != 0) + 1 if n else np.empty(0, np.int64)
    starts = np.concatenate([[0], cuts]) if n else np.empty(0, np.int64)
    ends = np.concatenate([cuts, [n]]) if n else np.empty(0, np.int64)
    split_of_end = {s: np.asarray(samples[s]) for s in SPLITS}
    cols: dict[str, list] = {k: [] for k in (
        "segment_id", "symbol", "run_id", "start_ts_ms", "end_ts_ms", "rows", "gap_before_ms",
        "gap_kind", "internal_holes", "max_internal_hole_ms", "samples_train", "samples_val",
        "samples_test")}
    last_end: dict[int, int] = {}
    summary: dict = {"segments": int(len(starts)), "per_symbol": {}}
    for a, b in zip(starts, ends, strict=True):
        sid = int(sym[a])
        name = symbols[sid]
        d = np.diff(ts[a:b])
        holes = d[d != cadence]
        gap = None if sid not in last_end else int(ts[a] - last_end[sid])
        kind = ("first" if gap is None else
                "session_gap" if gap > session_gap_ms else "quality_break")
        last_end[sid] = int(ts[b - 1])
        k = int(seg[a] // 10**9)
        for key, v in (("segment_id", int(seg[a])), ("symbol", name),
                       ("run_id", runs[k]["run_id"] if k < len(runs) else None),
                       ("start_ts_ms", int(ts[a])), ("end_ts_ms", int(ts[b - 1])),
                       ("rows", int(b - a)), ("gap_before_ms", gap), ("gap_kind", kind),
                       ("internal_holes", int(len(holes))),
                       ("max_internal_hole_ms", int(holes.max()) if len(holes) else 0)):
            cols[key].append(v)
        for s in SPLITS:
            e = split_of_end[s]
            cols[f"samples_{s}"].append(int(np.sum((e >= a) & (e < b))))
        ps = summary["per_symbol"].setdefault(name, {
            "segments": 0, "rows": 0, "observed_seconds": 0.0, "session_gaps": 0,
            "quality_breaks": 0, "longest_gap_ms": 0, "internal_holes": 0})
        ps["segments"] += 1
        ps["rows"] += int(b - a)
        ps["observed_seconds"] += float((b - a) * cadence / 1000)
        ps["internal_holes"] += int(len(holes))
        if gap is not None:
            ps["session_gaps" if kind == "session_gap" else "quality_breaks"] += 1
            ps["longest_gap_ms"] = max(ps["longest_gap_ms"], gap)
    summary["thresholds"] = {"session_gap_ms": session_gap_ms, "cadence_ms": cadence}
    return cols, summary


_SEGMENT_SCHEMA = pa.schema([
    ("segment_id", pa.int64()), ("symbol", pa.string()), ("run_id", pa.string()),
    ("start_ts_ms", pa.int64()), ("end_ts_ms", pa.int64()), ("rows", pa.int64()),
    ("gap_before_ms", pa.int64()), ("gap_kind", pa.string()), ("internal_holes", pa.int64()),
    ("max_internal_hole_ms", pa.int64()), ("samples_train", pa.int64()),
    ("samples_val", pa.int64()), ("samples_test", pa.int64()),
])


def _samples_table(ds: Path, base: dict, rows: dict, symbols: list[str]):
    """All samples of the three splits, chronological inside each split. Identical for both
    variants (same function, same input)."""
    L_ = base["sequence_length"]
    parts: dict[str, list] = {}
    n_total = 0
    per_split_end = {}
    for split in SPLITS:
        z = np.load(ds / f"samples_{split}.npz")
        n = len(z["end_row"])
        n_total += n
        per_split_end[split] = z["end_row"]
        cols = {
            "split": [split] * n, "end_row": z["end_row"].astype(np.int64),
            "start_row": z["end_row"].astype(np.int64) - L_ + 1,
            "ts_ms": z["ts_ms"].astype(np.int64),
            "symbol": [symbols[i] for i in z["symbol_id"]],
            "segment_id": rows["segment_id"][z["end_row"]].astype(np.int64),
            "label": z["label"].astype(np.int8),
            "label_name": [L.CLASS_NAMES[v] if v >= 0 else None for v in z["label"]],
        }
        for key in z.files:  # other horizons and label-side metadata (never model inputs)
            if key not in ("end_row", "ts_ms", "symbol_id", "label"):
                cols[key] = z[key].astype(np.int8 if key.startswith(("label_", "impulse_start"))
                                          else np.int64)
        for k, v in cols.items():
            parts.setdefault(k, []).append(v)
    merged = {k: (np.concatenate(v) if not isinstance(v[0], list) else sum(v, []))
              for k, v in parts.items()}
    merged["sample_id"] = np.arange(n_total, dtype=np.int64)
    order = ["sample_id", "split", "end_row", "start_row", "ts_ms", "symbol", "segment_id",
             "label", "label_name"] + [k for k in merged if k not in (
                 "sample_id", "split", "end_row", "start_row", "ts_ms", "symbol", "segment_id",
                 "label", "label_name")]
    table = pa.table({k: merged[k] for k in order})
    ts = merged["ts_ms"]
    table = table.append_column("timestamp", pa.array(ts, type=pa.timestamp("ms", tz="UTC")))
    return table, per_split_end


def _drift(X, ends: dict[str, np.ndarray], names: list[str], n_base: int, limit=50_000) -> dict:
    """How far validation/test windows sit from the training distribution in training z-units
    (normalized variant only): mean z of the decision row per feature, largest absolute values."""
    out = {}
    for split in ("val", "test"):
        e = ends[split]
        if len(e) == 0:
            continue
        pick = e[np.linspace(0, len(e) - 1, min(len(e), limit)).astype(np.int64)]
        m = np.asarray(X[np.sort(pick)][:, :n_base], np.float64).mean(axis=0)
        top = np.argsort(-np.abs(m))[:8]
        out[split] = {"max_abs_mean_z": round(float(np.abs(m).max()), 4),
                      "top_features": {names[i]: round(float(m[i]), 4) for i in top}}
    return out


def export_parquet(
    ml: Path, dataset_id: str, active: list[dict], label_cfg, impulse_cfg,
    inc: IncrementalConfig, out_root: Path, pid: str, *, force: bool = False,
    make_zip: bool = False,
) -> dict:
    """Write ``<out_root>/<dataset_id>/{normalized,not_normalized}`` (Parquet + manifest)."""
    ds = Path(ml) / "sequences" / dataset_id
    final = Path(out_root) / dataset_id
    summary_path = final / "export_summary.json"
    if summary_path.exists() and not force:
        return {**json.loads(summary_path.read_text(encoding="utf-8")), "reused": True}
    base = json.loads((ds / "manifest.json").read_text(encoding="utf-8"))
    tmp = final.with_name(final.name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    rows = {k: v for k, v in np.load(ds / "rows.npz").items()}
    total = int(base["rows"])
    names, symbols = base["columns"], base["symbols"]
    cadence = base["cadence_ms"]
    run_ids = [u["run_id"] for u in active]
    manifests = _ordered_manifests(Path(ml), run_ids)
    specs = specs_from_manifest(manifests[0])
    norm = json.loads((ds / "normalization.json").read_text(encoding="utf-8"))
    X = np.load(ds / "features.npy", mmap_mode="r")
    samples_tbl, ends = _samples_table(ds, base, rows, symbols)
    seg_cols, seg_summary = _segment_table(
        rows, symbols, ends, base["provenance"]["runs"], cadence, inc.session_gap_ms)
    checks: dict = {}

    def write_variant(variant: str) -> Path:
        d = tmp / variant
        d.mkdir()
        meta = {"obis_format": EXPORT_FORMAT, "obis_variant": variant,
                "obis_dataset_id": dataset_id, "obis_feature_columns": json.dumps(names)}
        schema = _obs_schema(names, meta)
        with pq.ParquetWriter(d / "observations.parquet", schema, compression="zstd") as w:
            if variant == "normalized":
                for a in range(0, total, inc.row_group_rows * 4):
                    b = min(total, a + inc.row_group_rows * 4)
                    w.write_table(_obs_table(schema, a, rows["ts_ms"][a:b],
                                             rows["symbol_id"][a:b], symbols,
                                             rows["segment_id"][a:b], X[a:b]),
                                  row_group_size=inc.row_group_rows)
            else:
                pos = 0
                for seg in raw_feature_segments(Path(ml), run_ids, label_cfg, impulse_cfg):
                    n = len(seg.ts)
                    if n == 0:
                        continue
                    if (pos + n > total or not np.array_equal(seg.ts, rows["ts_ms"][pos:pos + n])
                            or np.any(rows["segment_id"][pos:pos + n] != seg.segment_id)):
                        raise IncrementalError("raw feature rows do not line up with the dataset")
                    block = raw_matrix(seg.X, specs)
                    _check_consistency(block, seg, pos, rows, X, specs, norm, symbols, checks)
                    for a in range(0, n, inc.row_group_rows * 4):
                        b = min(n, a + inc.row_group_rows * 4)
                        w.write_table(_obs_table(schema, pos + a, rows["ts_ms"][pos + a:pos + b],
                                                 rows["symbol_id"][pos + a:pos + b], symbols,
                                                 rows["segment_id"][pos + a:pos + b], block[a:b]),
                                      row_group_size=inc.row_group_rows)
                    pos += n
                if pos != total:
                    raise IncrementalError("raw feature rows do not cover the dataset")
        pq.write_table(samples_tbl, d / "samples.parquet", compression="zstd")
        pq.write_table(pa.table(seg_cols, schema=_SEGMENT_SCHEMA), d / "segments.parquet",
                       compression="zstd")
        return d

    dirs = {v: write_variant(v) for v in VARIANTS}
    norm_out = {**norm, "applied_to": "normalized variant only",
                "scale_invariance": {
                    "absolute_price_features_excluded": EXCLUDED,
                    "note": "model inputs are price-relative (bps, ratios, signed-log flows); "
                            "no raw BTC price level is an input"}}
    (dirs["normalized"] / "normalization.json").write_text(
        json.dumps(norm_out, indent=1), encoding="utf-8")
    checks["samples_identical"] = (_sha256(dirs["normalized"] / "samples.parquet")
                                   == _sha256(dirs["not_normalized"] / "samples.parquet"))
    checks["segments_identical"] = (_sha256(dirs["normalized"] / "segments.parquet")
                                    == _sha256(dirs["not_normalized"] / "segments.parquet"))
    a = pq.read_table(dirs["normalized"] / "observations.parquet", columns=list(META_COLUMNS))
    b = pq.read_table(dirs["not_normalized"] / "observations.parquet", columns=list(META_COLUMNS))
    checks["observation_keys_identical"] = bool(a.equals(b))
    sym_ts = rows["symbol_id"].astype(np.int64) * (1 << 50) + rows["ts_ms"]
    checks["duplicate_observations"] = int(len(sym_ts) - len(np.unique(sym_ts)))
    if not all(checks.get(k) for k in ("samples_identical", "segments_identical",
                                       "observation_keys_identical")) \
            or checks["duplicate_observations"]:
        raise IncrementalError(f"export consistency checks failed: {checks}")

    common = _common_manifest(base, norm, specs, names, seg_summary, active, pid, checks,
                              label_cfg, impulse_cfg, ends, rows)
    drift = _drift(X, ends, names, len(base["features"]), 50_000)
    results = {}
    for v in VARIANTS:
        m = json.loads(json.dumps(common))
        m["variant"] = v
        if v == "normalized":
            m["normalization"] = {
                "applied": True, "file": "normalization.json", "method": norm["method"],
                "fitted_on": norm["fitted_on"], "clip": norm["clip"],
                "transform_then_zscore": "log1p / signed log1p per feature, then z-score with "
                                         "training statistics, clip, missing -> 0 + __valid mask",
                "drift_of_val_test_in_train_z_units": drift}
        else:
            m["normalization"] = {
                "applied": False, "file": None,
                "values": "FeatureEngine outputs exactly as stored by the replay (f_<name> "
                          "columns): no log transform, no scaling, no clipping. Missing values "
                          "are 0 with the __valid column set to 0 (as in the normalized variant)."}
            for spec in m["features"]["specs"]:
                spec["applied_transform"] = "none"
        m["files"] = {"observations": "observations.parquet", "samples": "samples.parquet",
                      "segments": "segments.parquet",
                      "normalization": "normalization.json" if v == "normalized" else None}
        m["checksums"] = {p.name: {"sha256": _sha256(p), "bytes": p.stat().st_size}
                          for p in sorted(dirs[v].glob("*.parquet"))}
        if v == "normalized":
            m["checksums"]["normalization.json"] = {
                "sha256": _sha256(dirs[v] / "normalization.json"),
                "bytes": (dirs[v] / "normalization.json").stat().st_size}
        (dirs[v] / "manifest.json").write_text(json.dumps(m, indent=1), encoding="utf-8")
        problems = validate_export(dirs[v])
        if problems:
            raise IncrementalError(f"{v} export failed validation: {problems}")
        results[v] = {"dir": v,
                      "observations_bytes": m["checksums"]["observations.parquet"]["bytes"]}
    summary = {"dataset_id": dataset_id, "pipeline_id": pid, "created_utc": _now(),
               "dir": str(final), "variants": results, "samples": common["splits"]["counts"],
               "label_counts": {s: c["labels"] for s, c in common["splits"]["counts"].items()},
               "warnings": common["warnings"], "reused": False}
    if make_zip:
        for v in VARIANTS:
            zp = tmp / f"obis_{dataset_id}_{v}.zip"
            with zipfile.ZipFile(zp, "w", zipfile.ZIP_STORED) as zf:  # already compressed
                for f in sorted(dirs[v].iterdir()):
                    zf.write(f, f"obis_{dataset_id}_{v}/{f.name}")
            results[v]["zip"] = zp.name
    _write_json(tmp / "export_summary.json", summary)
    if final.exists():  # --force export: keep the old one beside, never delete it
        os.replace(final, final.with_name(f"{final.name}.replaced-{int(time.time())}"))
    os.replace(tmp, final)
    return summary


def _check_consistency(block, seg, pos, rows, X, specs, norm, symbols, checks) -> None:
    """Dataset A rows must equal normalize(transform(raw)) with the stored training statistics
    (verified on the first rows of every segment)."""
    n = min(len(seg.ts), 2000)
    g = symbols[int(rows["symbol_id"][pos])] if norm["method"] == "per_symbol" else "*"
    st = norm["groups"].get(g)
    if st is None:
        return
    t = transform(seg.X[:n], specs)
    z = normalize(t, np.asarray(st["mean"]), np.asarray(st["std"]), specs, norm["clip"])
    err = float(np.max(np.abs(z - np.asarray(X[pos:pos + n], np.float32))))
    checks["max_abs_difference_A_vs_recomputed_from_B"] = max(
        err, checks.get("max_abs_difference_A_vs_recomputed_from_B", 0.0))
    if err > 1e-3:
        raise IncrementalError(f"normalized rows differ from recomputed values by {err}")


def _common_manifest(base, norm, specs, names, seg_summary, active, pid, checks,
                     label_cfg, impulse_cfg, ends, rows) -> dict:
    cfg = base["label_config"]
    counts = {}
    for s in SPLITS:
        z = base["label_counts"][s]
        c = z["primary"]
        first = last = None
        e = ends[s]
        if len(e):
            ts = rows["ts_ms"][e]
            first, last = int(ts.min()), int(ts.max())
        counts[s] = {"samples": z["samples"],
                     "labels": {k: v for k, v in c.items() if k != "unlabelled"},
                     "first_ts_ms": first, "last_ts_ms": last,
                     "first_timestamp": _utc(first), "last_timestamp": _utc(last)}
    tr = base["source_time_range_ms"]
    return {
        "format": EXPORT_FORMAT, "dataset_id": base["dataset_id"], "pipeline_id": pid,
        "created_utc": _now(),
        "time_range": {"first_ts_ms": tr[0] if tr else None, "last_ts_ms": tr[1] if tr else None,
                       "first_timestamp": _utc(tr[0]) if tr else None,
                       "last_timestamp": _utc(tr[1]) if tr else None},
        "rows": base["rows"], "symbols": base["symbols"],
        "sequence": {
            "length": base["sequence_length"], "cadence_ms": base["cadence_ms"],
            "stride_steps": base["dataset_config"]["stride"],
            "window": "sample i = rows [end_row-length+1, end_row] of observations.parquet "
                      "(row_id == row position); every window is contiguous on the observation "
                      "grid and lies inside one segment of one symbol"},
        "features": {
            "n_columns": len(names), "columns": names,
            "base_features": [s["name"] for s in base["features"]],
            "mask_columns": [n for n in names if n.endswith("__valid")],
            "specs": [{"name": s["name"], "schema_transform": s["transform"],
                       "applied_transform": s["transform"], "missing": s["missing"],
                       "column_index": i} for i, s in enumerate(base["features"])],
            "feature_version": base["provenance"]["runs"][0]["feature_version"],
            "dtype": "float32", "order": "observations.parquet columns after the 5 metadata "
                                         "columns, in this order"},
        "labels": {
            "column": "label", "name_column": "label_name", "classes": base["classes"],
            "class_order": [base["classes"][str(i)] for i in range(len(base["classes"]))],
            "method": base["label_method"], "primary_horizon_ms":
                cfg.get("primary_horizon_ms"), "config": cfg,
            "label_reach_ms": base["label_reach_ms"],
            "note": "labels are identical in both variants and never normalized; other label "
                    "columns in samples.parquet (label_<h>ms, impulse_start*, movement_start_ts, "
                    "confirmation_ts, strength) use future prices and are never model inputs"},
        "splits": {
            "column": "split", "names": list(SPLITS), "boundaries": base["split_boundaries"],
            "embargo_ms": base["dataset_config"]["embargo_ms"],
            "train_fraction": base["dataset_config"]["train_fraction"],
            "val_fraction": base["dataset_config"]["val_fraction"], "counts": counts,
            "policy": "chronological by decision time over ALL sessions; train/val labels may not "
                      "reach the next boundary (purge) and val/test windows start >= embargo_ms "
                      "after it"},
        "sources": {
            "units": [{"run_id": u["run_id"], "symbol": u["symbol"],
                       "start": _utc(u["start_ms"]), "end": _utc(u["end_ms"]),
                       "raw_hours": len(u["hours"]),
                       "content_fingerprint": stable_hash(sorted(u["hour_fingerprints"].items()))}
                      for u in active],
            "source_digest": stable_hash([(u["run_id"], u.get("output_digest")) for u in active]),
            "raw_data_included": False},
        "continuity": seg_summary | {
            "policy": "segments end at any depth-sequence break, trade-id gap, invalid book or "
                      "storage loss; observations are never created for missing time; a window "
                      "must be one contiguous run of grid steps inside one segment"},
        "integrity": checks,
        "rejections": base["rejections"],
        "versions": {"dataset": base["dataset_version"], "export": EXPORT_FORMAT},
        "warnings": base["warnings"],
    }


# ------------------------------------------------------------------ export validation


def validate_export(directory: Path) -> list[str]:
    """Independent check of one exported variant using only its Parquet files and manifest."""
    d = Path(directory)
    problems: list[str] = []
    try:
        m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"unreadable manifest: {exc}"]
    if m.get("format") != EXPORT_FORMAT:
        return [f"unknown format {m.get('format')!r}"]
    for name, info in m["checksums"].items():
        if not (d / name).exists() or _sha256(d / name) != info["sha256"]:
            problems.append(f"{name}: missing or checksum mismatch")
    if problems:
        return problems
    names = m["features"]["columns"]
    pf = pq.ParquetFile(d / "observations.parquet")
    if pf.schema_arrow.names != list(META_COLUMNS) + names:
        return ["observations.parquet columns differ from the manifest feature order"]
    if pf.metadata.num_rows != m["rows"]:
        return [f"row count {pf.metadata.num_rows} != manifest {m['rows']}"]
    meta = pq.read_table(d / "observations.parquet", columns=["row_id", "ts_ms", "segment_id"])
    row_id, ts, seg = (meta[c].to_numpy() for c in ("row_id", "ts_ms", "segment_id"))
    cad, L_ = m["sequence"]["cadence_ms"], m["sequence"]["length"]
    if not np.array_equal(row_id, np.arange(len(row_id))):
        problems.append("row_id is not the row position")
    if np.any(ts % cad):
        problems.append("a timestamp is not on the observation grid")
    same = seg[1:] == seg[:-1]
    if np.any(np.diff(ts)[same] < cad):
        problems.append("timestamps are not strictly increasing inside a segment")
    clip = m["normalization"].get("clip")
    bad = 0
    for batch in pf.iter_batches(batch_size=100_000, columns=names):
        a = np.column_stack([c.to_numpy(zero_copy_only=False) for c in batch.columns])
        bad += int((~np.isfinite(a)).sum())
        if clip is not None and np.abs(a).max() > clip + 1e-3:
            bad += 1
        for j, n in enumerate(names):
            if n.endswith("__valid") and not np.isin(a[:, j], (0.0, 1.0)).all():
                bad += 1
    if bad:
        problems.append(f"{bad} non-finite, out-of-clip or non-binary feature values")
    s = pq.read_table(d / "samples.parquet").to_pandas()
    classes = {int(k) for k in m["labels"]["classes"]}
    if not s["label"].isin(classes).all():
        problems.append("a sample label is not one of the manifest classes")
    if len(s) and (s["start_row"].min() < 0 or s["end_row"].max() >= len(row_id)):
        problems.append("a window index is out of range")
        return problems
    a, b = s["start_row"].to_numpy(), s["end_row"].to_numpy()
    if np.any(seg[a] != seg[b]):
        problems.append("a window crosses a segment boundary")
    if np.any(ts[b] - ts[a] != (L_ - 1) * cad):
        problems.append("a window is not contiguous on the observation grid")
    if np.any(ts[b] != s["ts_ms"].to_numpy()):
        problems.append("a sample timestamp differs from its last observation")
    reach, emb = m["labels"]["label_reach_ms"], m["splits"]["embargo_ms"]
    ext = {}
    for sp in SPLITS:
        g = s[s["split"] == sp]
        if len(g):
            if np.any(np.diff(g["ts_ms"].to_numpy()) < 0):
                problems.append(f"{sp}: samples are not chronological")
            ext[sp] = (int(ts[g["start_row"].to_numpy()].min()), int(g["ts_ms"].max()))
    present = [x for x in SPLITS if x in ext]
    for x, y in zip(present, present[1:], strict=False):
        if ext[x][1] + reach + emb > ext[y][0]:
            problems.append(f"leakage: {x} labels reach within the embargo of {y} windows")
    return problems


__all__ = [
    "IncrementalConfig", "IncrementalError", "Ledger", "PipelineError", "export_parquet",
    "load_incremental_config", "plan_symbol", "prepare", "raw_matrix", "scan_raw_hours",
    "validate_export",
]

