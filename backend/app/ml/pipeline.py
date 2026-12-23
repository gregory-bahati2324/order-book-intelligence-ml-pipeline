"""Offline jobs: replay -> features, features -> labels, features + labels -> dataset."""

from __future__ import annotations

import hashlib
import json
import os
import pickle
import shutil
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import numpy as np
import psutil

from app.ml import labels as L
from app.ml import labels_impulse as LI
from app.ml.config import (
    DATASET_VERSION,
    IMPULSE_LABEL_VERSION,
    LABEL_VERSION,
    ImpulseLabelConfig,
    REPLAY_VERSION,
    DatasetConfig,
    LabelConfig,
    ReplayConfig,
    code_fingerprint,
    replay_fingerprint,
    stable_hash,
    to_dict,
)
from app.ml.dataset import SegmentData, build_dataset
from app.ml.feature_schema import FeatureSpec, feature_specs
from app.ml.replay import ReplayEngine
from app.ml.store import (
    HOUR_MS,
    IMPULSE_EVENT_SCHEMA,
    IMPULSE_SAMPLE_SCHEMA,
    LABEL_SCHEMA,
    PATH_SCHEMA,
    SEGMENT_SCHEMA,
    RawSource,
    exclusions_from_gaps,
    feature_schema_pa,
    file_hour,
    hour_dir,
    observation_columns,
    path_columns,
    read_columns,
    read_gap_records,
    run_dir,
    segment_columns,
    write_table,
)

KINDS = ("features", "mid_path", "segments")
Progress = Callable[[dict], None]


class PipelineError(RuntimeError):
    pass


class InsufficientDataError(PipelineError):
    """The inputs cannot produce a usable dataset; the message says why."""


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def load_manifest(ml_root: Path, run_id: str) -> dict:
    path = Path(ml_root) / "runs" / f"{run_id}.json"
    if not path.exists():
        raise PipelineError(f"unknown replay run {run_id!r}")
    return json.loads(path.read_text(encoding="utf-8"))


def list_runs(ml_root: Path) -> list[dict]:
    return [
        json.loads(p.read_text(encoding="utf-8"))
        for p in sorted((Path(ml_root) / "runs").glob("*.json"))
    ]


def record_failure(ml_root: Path, record: dict) -> None:
    path = Path(ml_root) / "_meta" / "replay_failures.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"time_ms": int(time.time() * 1000), **record}) + "\n")


def replay_symbol(
    data_dir: Path,
    symbol: str,
    cfg: ReplayConfig,
    start_ms: int | None = None,
    end_ms: int | None = None,
    exchange: str = "binance_usdm",
    force: bool = False,
    resume: bool = True,
    speed: float | None = None,
    batch_rows: int = 50_000,
    progress: Progress = lambda p: None,
    should_stop: Callable[[], bool] = lambda: False,
    tail_ms: int = 60_000,
    context_floor_ms: int | None = None,
    allow_no_trades: bool = False,
) -> dict:
    """Replay captured data and persist features, mid path and segments.

    A capture without any aggregate-trade file is refused (``PipelineError``) unless
    ``allow_no_trades``: absorption, sweep, delta and flow features cannot be measured
    without trades, so every row would be unusable and the run would only look successful.

    ``context_floor_ms`` (optional; used by the incremental preparation): never read raw hours
    before this time as warm-up context. Without it the replay starts at the last baseline
    received before ``start_ms``; for a capture session that begins after a pause that is a
    baseline of an EARLIER session, so that whole session would be replayed again only to be
    discarded. The caller places the floor only in a stretch without raw data, where it cannot
    remove usable context.

    The unit of work is one source hour: its output and a checkpoint of the complete
    engine state are written atomically, so an interrupted run continues exactly.
    The checkpoint is a pickle written by this program; do not load foreign files.
    """
    data_dir, symbol = Path(data_dir), symbol.upper()
    raw, ml = data_dir / "raw", data_dir / "ml"
    source = RawSource(raw, symbol, batch_rows)
    all_baselines = source.baselines()
    if not all_baselines:
        raise PipelineError(f"{symbol}: no order-book baselines found under {raw}")
    first_hour = None
    if start_ms is not None:
        # replay must begin at a baseline: take the last one received before the start
        before = [b.recv_time_ns // 1_000_000 for b in all_baselines
                  if b.recv_time_ns // 1_000_000 <= start_ms]
        anchor = before[-1] if before else start_ms
        first_hour = anchor - anchor % HOUR_MS - HOUR_MS
        if context_floor_ms is not None:
            first_hour = max(first_hour, context_floor_ms - context_floor_ms % HOUR_MS)
    stop_at = None if end_ms is None else end_ms + tail_ms  # tail completes label horizons
    hours = source.hours(first_hour, stop_at)
    if not hours:
        raise PipelineError(f"{symbol}: no depth or trade data in the requested range")
    if not allow_no_trades and not source.files("trades"):
        raise PipelineError(
            f"{symbol}: the capture under {raw} has depth data but NO aggregate-trade files "
            "(no trades/ directory). Trade-dependent features (absorption, sweep, delta, flow) "
            "cannot be computed. Recapture with the aggTrade stream on the /market route "
            "(see docs/ml/DATA_QUALITY.md) and check `python -m app.ml validate-raw`."
        )
    baselines = [
        b for b in all_baselines
        if (first_hour is None or b.recv_time_ns // 1_000_000 >= first_hour)
        and (stop_at is None or b.recv_time_ns // 1_000_000 < stop_at)
    ]
    gaps = read_gap_records(raw)
    # identity covers only what this job can read, so capture continuing elsewhere in time
    # does not change the id of a closed range
    exclusions = [
        e for e in exclusions_from_gaps(gaps, cfg.gap_pad_ms)
        if e.end_ms >= hours[0] and (stop_at is None or e.start_ms < stop_at)
    ]
    files = [
        (f.relative_to(raw).as_posix(), f.stat().st_size)
        for s in ("depth", "trades", "baselines")
        for f in source.files(s)
        if (file_hour(f) in hours if s != "baselines" else
            (first_hour is None or file_hour(f) >= first_hour)
            and (stop_at is None or file_hour(f) < stop_at))
    ]
    identity = {
        "exchange": exchange, "symbol": symbol, "start_ms": start_ms, "end_ms": end_ms,
        "tail_ms": tail_ms, "config": to_dict(cfg), "code": replay_fingerprint(),
        "version": REPLAY_VERSION, "files": files,
        "exclusions": [(e.start_ms, e.end_ms, e.reason) for e in exclusions],
    }
    if context_floor_ms is not None and start_ms is not None:
        identity["context_floor_ms"] = context_floor_ms  # absent otherwise: old run ids stay valid
    run_id = stable_hash(identity)
    manifest_path = ml / "runs" / f"{run_id}.json"
    ckpt = ml / "runs" / f"{run_id}.ckpt"
    dirs = {k: run_dir(ml, k, exchange, symbol, run_id) for k in KINDS}
    if force:
        for d in dirs.values():
            shutil.rmtree(d, ignore_errors=True)
        manifest_path.unlink(missing_ok=True)
        ckpt.unlink(missing_ok=True)
    if manifest_path.exists():
        previous = json.loads(manifest_path.read_text(encoding="utf-8"))
        if previous["status"] == "complete":
            return {**previous, "reused": True}

    specs = feature_specs(cfg.features)
    schema = feature_schema_pa(specs)
    version = stable_hash(to_dict(cfg.features), replay_fingerprint())
    done, carried, digest = 0, [], ""
    if resume and ckpt.exists():
        with open(ckpt, "rb") as fh:
            state = pickle.load(fh)
        engine, done, carried, digest = (
            state["engine"], state["done"], state["carried"], state["digest"]
        )
        engine.set_baselines(baselines)
    else:
        engine = ReplayEngine(symbol, cfg, baselines, exclusions)
    manifest = {
        "run_id": run_id, "status": "running", "exchange": exchange, "symbol": symbol,
        "start_ms": start_ms, "end_ms": end_ms, "feature_version": version,
        "replay_version": REPLAY_VERSION, "config": identity["config"],
        "source_files": len(files), "source_bytes": sum(s for _, s in files),
        "baselines": len(baselines), "hours_total": len(hours),
    }
    _write_json(manifest_path, {**manifest, "hours_done": done})
    proc = psutil.Process()
    t0, wall_ref, event_ref = time.monotonic(), time.monotonic(), None
    try:
        batches = source.batches(hours[done:], carried)
        for index in range(done, len(hours)):
            if should_stop():
                _write_json(manifest_path, {**manifest, "status": "interrupted",
                                            "hours_done": index})
                return {**manifest, "status": "interrupted", "hours_done": index}
            batch, carried = next(batches)
            engine.feed(batch.depths, batch.trades)
            if index == len(hours) - 1:
                engine.finish()
            out = engine.take_output()
            obs = [
                o for o in out.observations
                if (start_ms is None or o.ts_ms >= start_ms)
                and (end_ms is None or o.ts_ms < end_ms)
            ]
            rel = Path(hour_dir(batch.start_ms)) / "part.parquet"
            if obs:
                write_table(dirs["features"] / rel, schema,
                            observation_columns(exchange, symbol, version, specs, obs))
            if out.path:
                write_table(dirs["mid_path"] / rel, PATH_SCHEMA, path_columns(out.path))
            if out.segments:
                write_table(dirs["segments"] / rel, SEGMENT_SCHEMA,
                            segment_columns(out.segments))
            digest = _digest(digest, obs, out.path, out.segments)
            tmp = ckpt.with_name(ckpt.name + ".tmp")
            with open(tmp, "wb") as fh:
                pickle.dump({"engine": engine, "done": index + 1, "carried": carried,
                             "digest": digest}, fh)
            os.replace(tmp, ckpt)
            cpu = proc.cpu_times()
            progress({
                "symbol": symbol, "run_id": run_id, "hour": index + 1, "of": len(hours),
                "observations": engine.stats["observations"],
                "elapsed_s": round(time.monotonic() - t0, 1),
                "cpu_s": round(cpu.user + cpu.system, 1),
                "rss_mb": round(proc.memory_info().rss / 1e6, 1),
            })
            if speed and batch.depths:  # pacing only; has no effect on the results
                event_ref = event_ref or batch.depths[0].event_time_ms
                target = (batch.depths[-1].event_time_ms - event_ref) / 1000 / speed
                time.sleep(max(0.0, target - (time.monotonic() - wall_ref)))
    except Exception as exc:
        record_failure(ml, {"run_id": run_id, "symbol": symbol, "error": repr(exc)})
        _write_json(manifest_path, {**manifest, "status": "failed", "error": repr(exc)})
        raise
    warnings = []
    if engine.stats["depth_events_applied"] and not engine.stats["trades_applied"]:
        warnings.append(
            "no aggregate trade reached any segment's feature engine "
            f"(raw trades seen: {engine.stats['trades']}); trade-dependent features are "
            "unavailable for the whole run"
        )
    manifest.update(
        status="complete", hours_done=len(hours), stats=dict(engine.stats), warnings=warnings,
        output_digest=digest, storage_gap_records=len(gaps),
        analytics_gap_records=sum(1 for g in gaps if g.get("source") == "analytics"),
        exclusion_windows=len(exclusions),
    )
    _write_json(manifest_path, manifest)
    ckpt.unlink(missing_ok=True)
    return manifest


def _digest(previous: str, obs, path, segments) -> str:
    h = hashlib.sha256(previous.encode())
    for o in obs:
        h.update(repr((o.ts_ms, o.segment_id, o.last_update_id, o.mid, o.warm, o.flags,
                       o.values)).encode())
    h.update(repr([(p.segment_id, p.ts_ms, p.mid) for p in path]).encode())
    h.update(repr([(s.segment_id, s.start_ms, s.valid_end_ms, s.end_reason)
                   for s in segments]).encode())
    return h.hexdigest()


# ----------------------------------------------------------------- run reading


def specs_from_manifest(manifest: dict) -> list[FeatureSpec]:
    from app.analytics.extended import ExtendedConfig
    from app.analytics.features import FeatureConfig

    raw = manifest["config"]["features"]
    ext = raw.get("extended")
    kwargs = {k: tuple(v) if isinstance(v, list) else v for k, v in raw.items()
              if k not in ("pressure", "absorption", "sweep", "extended")}
    if ext is not None:
        kwargs["extended"] = ExtendedConfig(
            **{k: tuple(v) if isinstance(v, list) else v for k, v in ext.items()}
        )
    return feature_specs(FeatureConfig(**kwargs))


def iter_segments(ml_root: Path, manifest: dict) -> Iterator[dict]:
    """Yield one dict per replay segment with its observations and mid path (already cut
    at valid_end). Only segments still open are held in memory."""
    if manifest["status"] != "complete":
        raise PipelineError(f"run {manifest['run_id']} is {manifest['status']}, not complete")
    ml_root = Path(ml_root)
    specs = specs_from_manifest(manifest)
    schema = feature_schema_pa(specs)
    dirs = {k: run_dir(ml_root, k, manifest["exchange"], manifest["symbol"],
                       manifest["run_id"]) for k in KINDS}
    rels = sorted({p.relative_to(d) for d in dirs.values() for p in d.rglob("part.parquet")})
    open_obs: dict[int, list[tuple]] = {}
    open_path: dict[int, list[tuple]] = {}
    for rel in rels:
        f = dirs["features"] / rel
        if f.exists():
            c = read_columns(f, schema)
            seg = np.asarray(c["segment_id"], np.int64)
            ts = np.asarray(c["ts_ms"], np.int64)
            spread = np.asarray(c["spread_bps"], np.float64)
            warm = np.asarray(c["warm"], np.bool_)
            X = np.array(
                [[np.nan if v is None else v for v in c[f"f_{s.name}"]] for s in specs],
                np.float64,
            ).T
            for sid in np.unique(seg):
                m = seg == sid
                open_obs.setdefault(int(sid), []).append((ts[m], spread[m], warm[m], X[m]))
        f = dirs["mid_path"] / rel
        if f.exists():
            c = read_columns(f, PATH_SCHEMA)
            seg = np.asarray(c["segment_id"], np.int64)
            ts = np.asarray(c["ts_ms"], np.int64)
            mid = np.asarray(c["mid"], np.float64)
            for sid in np.unique(seg):
                m = seg == sid
                open_path.setdefault(int(sid), []).append((ts[m], mid[m]))
        f = dirs["segments"] / rel
        if not f.exists():
            continue
        c = read_columns(f, SEGMENT_SCHEMA)
        for i, sid in enumerate(c["segment_id"]):
            obs = open_obs.pop(sid, None)
            path = open_path.pop(sid, None)
            if obs is None or path is None:
                continue
            ts, spread, warm, X = (np.concatenate([o[j] for o in obs]) for j in range(4))
            pts, mids = (np.concatenate([p[j] for p in path]) for j in range(2))
            end = c["valid_end_ms"][i]
            keep, pkeep = ts <= end, pts <= end
            yield {
                "symbol": manifest["symbol"], "segment_id": sid, "rel": rel,
                "start_ms": c["start_ms"][i], "valid_end_ms": end,
                "ts": ts[keep], "spread_bps": spread[keep], "warm": warm[keep], "X": X[keep],
                "path_ts": pts[pkeep], "path_mid": mids[pkeep],
            }


# ---------------------------------------------------------------------- labels


def label_id(cfg: LabelConfig) -> str:
    return stable_hash(to_dict(cfg), LABEL_VERSION, code_fingerprint("ml/labels.py"))


def label_run(
    ml_root: Path, run_id: str, cfg: LabelConfig, force: bool = False,
    progress: Progress = lambda p: None,
) -> dict:
    ml_root = Path(ml_root)
    manifest = load_manifest(ml_root, run_id)
    lid = label_id(cfg)
    out = run_dir(ml_root, "movement_labels", manifest["exchange"], manifest["symbol"],
                  run_id) / f"labels={lid}"
    summary_path = out / "summary.json"
    if summary_path.exists() and not force:
        return json.loads(summary_path.read_text(encoding="utf-8"))
    shutil.rmtree(out, ignore_errors=True)
    per_h = {
        str(h): {**dict.fromkeys(L.CLASS_NAMES, 0), **dict.fromkeys(L.STATUS_NAMES, 0)}
        for h in cfg.horizons_ms
    }
    pending: dict[Path, dict[str, list]] = {}

    def flush(keep: Path | None = None) -> None:
        for rel in [r for r in pending if r != keep]:
            write_table(out / rel, LABEL_SCHEMA, pending.pop(rel))

    segments = 0
    for seg in iter_segments(ml_root, manifest):
        flush(keep=seg["rel"])
        cols = pending.setdefault(seg["rel"], {n: [] for n in LABEL_SCHEMA.names})
        segments += 1
        warm = seg["warm"]
        ts = seg["ts"][warm]
        for h in cfg.horizons_ms:
            r = L.label_segment(ts, seg["spread_bps"][warm], seg["path_ts"], seg["path_mid"],
                                seg["start_ms"], seg["valid_end_ms"], h, cfg)
            n = len(ts)
            for i, name in enumerate(L.CLASS_NAMES):
                per_h[str(h)][name] += int(np.sum(r["label"] == i))
            for i, name in enumerate(L.STATUS_NAMES):
                per_h[str(h)][name] += int(np.sum(r["status"] == i))
            cols["exchange"] += [manifest["exchange"]] * n
            cols["symbol"] += [seg["symbol"]] * n
            cols["segment_id"] += [seg["segment_id"]] * n
            cols["decision_ts_ms"] += ts.tolist()
            cols["horizon_ms"] += [h] * n
            cols["label"] += r["label"].tolist()
            cols["label_name"] += [L.CLASS_NAMES[v] if v >= 0 else None for v in r["label"]]
            cols["status"] += r["status"].tolist()
            cols["ambiguous"] += r["ambiguous"].tolist()
            for c in L.FLOAT_COLS:
                cols[c] += [None if np.isnan(v) else float(v) for v in r[c]]
            for c in L.INT_COLS:
                cols[c] += [None if v < 0 else int(v) for v in r[c]]
            cols["label_config_id"] += [lid] * n
            cols["label_version"] += [LABEL_VERSION] * n
        progress({"symbol": seg["symbol"], "segment": seg["segment_id"], "rows": len(ts)})
    flush()
    summary = {"run_id": run_id, "label_config_id": lid, "symbol": manifest["symbol"],
               "config": to_dict(cfg), "segments": segments, "per_horizon_ms": per_h}
    _write_json(summary_path, summary)
    return summary


def _labelled_segments(ml_root: Path, run_id: str, cfg: LabelConfig) -> Iterator[SegmentData]:
    manifest = load_manifest(ml_root, run_id)
    base = run_dir(ml_root, "movement_labels", manifest["exchange"], manifest["symbol"],
                   run_id) / f"labels={label_id(cfg)}"
    cached: tuple[Path, dict] | None = None
    for seg in iter_segments(ml_root, manifest):
        if cached is None or cached[0] != seg["rel"]:
            c = read_columns(base / seg["rel"], LABEL_SCHEMA)
            cached = (seg["rel"], {
                k: np.asarray(c[k], np.int64)
                for k in ("segment_id", "decision_ts_ms", "horizon_ms", "label", "status")
            })
        c = cached[1]
        n = len(seg["ts"])
        labels, status = {}, {}
        for h in cfg.horizons_ms:
            m = (c["segment_id"] == seg["segment_id"]) & (c["horizon_ms"] == h)
            lab = np.full(n, L.NO_LABEL, np.int8)
            st = np.full(n, L.INCOMPLETE, np.int8)
            ts = c["decision_ts_ms"][m]
            pos = np.searchsorted(seg["ts"], ts)
            if len(ts) != int(seg["warm"].sum()) or np.any(seg["ts"][pos] != ts):
                raise PipelineError("labels do not match the features; rerun with --force")
            lab[pos], st[pos] = c["label"][m], c["status"][m]
            labels[h], status[h] = lab, st
        yield SegmentData(seg["symbol"], seg["segment_id"], seg["ts"], seg["X"], seg["warm"],
                          labels, status)


# ------------------------------------------------------- impulse onset labels (method v2)


def impulse_label_id(cfg: ImpulseLabelConfig) -> str:
    # labels.py is included because the volatility estimate is imported from it
    return stable_hash(to_dict(cfg), IMPULSE_LABEL_VERSION,
                       code_fingerprint("ml/labels_impulse.py", "ml/labels.py"))


def impulse_dir(ml_root: Path, manifest: dict, label_id_: str) -> Path:
    return run_dir(Path(ml_root), "impulse_labels", manifest["exchange"], manifest["symbol"],
                   manifest["run_id"]) / f"labels={label_id_}"


def _event_columns(
    manifest: dict, seg: dict, events: list[LI.Event], lid: str, cols: dict[str, list],
) -> None:
    for k, e in enumerate(events):
        row = {
            "exchange": manifest["exchange"], "symbol": seg["symbol"],
            "segment_id": int(seg["segment_id"]), "event_id": int(seg["segment_id"]) * 1_000_000 + k,
            "direction": e.direction, "label": e.label, "label_name": L.CLASS_NAMES[e.label],
            "outcome": e.outcome, "movement_start_ts": e.movement_start_ts,
            "origin_ts": e.origin_ts, "onset_ts": e.onset_ts, "sharp_ts": e.sharp_ts,
            "confirmation_ts": e.confirmation_ts, "peak_ts": e.peak_ts,
            "end_ts": e.end_ts, "origin_price": e.origin_price, "onset_price": e.onset_price,
            "sharp_price": e.sharp_price, "confirm_price": e.confirm_price, "peak_price": e.peak_price,
            "sigma_bps": e.sigma_bps, "onset_bps": e.onset_bps, "sharp_bps": e.sharp_bps,
            "confirm_bps": e.confirm_bps,
            "strong_bps": e.strong_bps, "peak_bps": e.peak_bps, "strength": e.strength,
            "strength_name": LI.STRENGTH_NAMES.get(e.strength), "duration_ms": e.duration_ms,
            "time_to_confirm_ms": e.time_to_confirm_ms, "label_config_id": lid,
            "label_version": IMPULSE_LABEL_VERSION,
        }
        for name in IMPULSE_EVENT_SCHEMA.names:
            cols[name].append(row[name])


def _sample_columns(
    manifest: dict, seg: dict, events: list[LI.Event], samples: list[LI.Sample], lid: str,
    cols: dict[str, list],
) -> None:
    path_ts, path_mid = seg["path_ts"], seg["path_mid"]
    for sm in samples:
        e = events[sm.event] if sm.event >= 0 else None
        i = int(np.searchsorted(path_ts, sm.ts, side="right")) - 1
        row = {
            "exchange": manifest["exchange"], "symbol": seg["symbol"],
            "segment_id": int(seg["segment_id"]), "decision_ts_ms": sm.ts, "label": sm.label,
            "label_name": L.CLASS_NAMES[sm.label], "role": "event" if e else "neutral",
            "event_id": int(seg["segment_id"]) * 1_000_000 + sm.event if e else None,
            "movement_start_ts": e.movement_start_ts if e else None,
            "confirmation_ts": e.confirmation_ts if e else None,
            "lead_ms": e.movement_start_ts - sm.ts if e else None,
            "strength": e.strength if e else LI.NO_STRENGTH,
            "decision_mid": float(path_mid[i]) if i >= 0 else None,
            "label_config_id": lid, "label_version": IMPULSE_LABEL_VERSION,
        }
        for name in IMPULSE_SAMPLE_SCHEMA.names:
            cols[name].append(row[name])


def impulse_label_run(
    ml_root: Path, run_id: str, cfg: ImpulseLabelConfig, force: bool = False,
    progress: Progress = lambda p: None,
) -> dict:
    """Impulse onset labels of a replay run. Independent of (and never overwriting) the legacy
    labels of the same run, so the two methods can be compared side by side."""
    ml_root = Path(ml_root)
    manifest = load_manifest(ml_root, run_id)
    lid = impulse_label_id(cfg)
    out = impulse_dir(ml_root, manifest, lid)
    summary_path = out / "summary.json"
    if summary_path.exists() and not force:
        return json.loads(summary_path.read_text(encoding="utf-8"))
    shutil.rmtree(out, ignore_errors=True)
    pending: dict[Path, dict[str, dict[str, list]]] = {}

    def flush(keep: Path | None = None) -> None:
        for rel in [r for r in pending if r != keep]:
            tables = pending.pop(rel)
            write_table(out / "events" / rel, IMPULSE_EVENT_SCHEMA, tables["events"])
            write_table(out / "samples" / rel, IMPULSE_SAMPLE_SCHEMA, tables["samples"])

    outcomes = dict.fromkeys(LI.OUTCOMES, 0)
    strengths = {n: {"small": 0, "strong": 0} for n in ("UP", "DOWN")}
    samples_n = dict.fromkeys(L.CLASS_NAMES, 0)
    segments = 0
    for seg in iter_segments(ml_root, manifest):
        flush(keep=seg["rel"])
        tables = pending.setdefault(seg["rel"], {
            "events": {n: [] for n in IMPULSE_EVENT_SCHEMA.names},
            "samples": {n: [] for n in IMPULSE_SAMPLE_SCHEMA.names},
        })
        segments += 1
        warm = seg["warm"]
        events, samples = LI.label_segment(
            seg["ts"][warm], seg["spread_bps"][warm], seg["path_ts"], seg["path_mid"],
            seg["start_ms"], seg["valid_end_ms"], cfg)
        _event_columns(manifest, seg, events, lid, tables["events"])
        _sample_columns(manifest, seg, events, samples, lid, tables["samples"])
        for e in events:
            outcomes[e.outcome] += 1
            if e.outcome == LI.MOVEMENT:
                strengths[L.CLASS_NAMES[e.label]][LI.STRENGTH_NAMES[e.strength]] += 1
        for sm in samples:
            samples_n[L.CLASS_NAMES[sm.label]] += 1
        progress({"symbol": seg["symbol"], "segment": seg["segment_id"], "events": len(events),
                  "samples": len(samples)})
    flush()
    summary = {
        "method": LI.METHOD, "label_version": IMPULSE_LABEL_VERSION, "run_id": run_id,
        "label_config_id": lid, "symbol": manifest["symbol"], "config": to_dict(cfg),
        "segments": segments, "outcomes": outcomes, "movements_by_strength": strengths,
        "samples": samples_n,
    }
    _write_json(summary_path, summary)
    return summary


def _array(values: list, dtype, missing=-1) -> np.ndarray:
    return np.asarray([missing if v is None else v for v in values], dtype)


def _impulse_labelled_segments(
    ml_root: Path, run_id: str, cfg: ImpulseLabelConfig
) -> Iterator[SegmentData]:
    """Per-observation arrays rebuilt from the sparse stored decisions. Observations without a
    stored decision are NO_LABEL (quiet-zone neutrals skipped by spacing, movement run-ups,
    false breakouts, ...): they are simply not training samples."""
    manifest = load_manifest(ml_root, run_id)
    base = impulse_dir(ml_root, manifest, impulse_label_id(cfg))
    cached: tuple | None = None
    for seg in iter_segments(ml_root, manifest):
        rel = seg["rel"]
        if cached is None or cached[0] != rel:
            cs = read_columns(base / "samples" / rel, IMPULSE_SAMPLE_SCHEMA)
            ce = read_columns(base / "events" / rel, IMPULSE_EVENT_SCHEMA)
            cached = (rel, cs, ce)
        _, cs, ce = cached
        n = len(seg["ts"])
        pick = np.asarray(cs["segment_id"], np.int64) == seg["segment_id"]
        ts = np.asarray(cs["decision_ts_ms"], np.int64)[pick]
        pos = np.searchsorted(seg["ts"], ts)
        if len(ts) and (pos.max() >= n or np.any(seg["ts"][np.minimum(pos, n - 1)] != ts)):
            raise PipelineError("labels do not match the features; rerun with --force")
        lab = np.full(n, L.NO_LABEL, np.int8)
        st = np.full(n, LI.NOT_SELECTED, np.int8)
        lab[pos] = np.asarray(cs["label"], np.int8)[pick]
        st[pos] = LI.OK
        meta = {}
        for name in ("movement_start_ts", "confirmation_ts", "strength"):
            col = np.full(n, -1, np.int64)
            col[pos] = _array(cs[name], np.int64)[pick]
            meta[name] = col
        ev = np.asarray(ce["segment_id"], np.int64) == seg["segment_id"]
        events = {
            name: np.asarray(ce[name], np.int64)[ev]
            for name in ("movement_start_ts", "onset_ts", "sharp_ts", "confirmation_ts", "peak_ts",
                         "end_ts", "duration_ms")
        }
        events["direction"] = np.asarray(ce["direction"], np.int8)[ev]
        events["strength"] = np.asarray(ce["strength"], np.int8)[ev]
        events["outcome"] = np.asarray(
            [LI.OUTCOMES.index(o) for o, k in zip(ce["outcome"], ev, strict=True) if k], np.int8)
        events["peak_bps"] = np.asarray(ce["peak_bps"], np.float64)[ev]
        events["sigma_bps"] = np.asarray(ce["sigma_bps"], np.float64)[ev]
        primary = cfg.primary_horizon_ms
        yield SegmentData(
            seg["symbol"], seg["segment_id"], seg["ts"], seg["X"], seg["warm"],
            {primary: lab}, {primary: st}, meta=meta, events=events,
            status_names=LI.STATUS_NAMES,
        )


# --------------------------------------------------------------------- dataset


def build_from_runs(
    ml_root: Path, run_ids: list[str], label_cfg: LabelConfig, cfg: DatasetConfig,
    force: bool = False, progress: Progress = lambda p: None,
    impulse_cfg: ImpulseLabelConfig | None = None,
) -> dict:
    """Dataset from replay runs. With ``impulse_cfg`` the labels are impulse onset labels
    (method v2); otherwise the legacy first-passage labels of ``label_cfg``."""
    ml_root = Path(ml_root)
    manifests = [load_manifest(ml_root, r) for r in run_ids]
    if not manifests:
        raise PipelineError("no replay runs given")
    if len({m["feature_version"] for m in manifests}) != 1:
        raise PipelineError("runs were produced with different feature versions")
    if len({m["config"]["cadence_ms"] for m in manifests}) != 1:
        raise PipelineError("runs use different observation cadences")
    # overlapping runs of one symbol would put identical windows in the dataset twice
    for i, a in enumerate(manifests):
        for b in manifests[i + 1:]:
            if a["symbol"] != b["symbol"]:
                continue
            lo = max(a["start_ms"] or 0, b["start_ms"] or 0)
            hi = min(a["end_ms"] or 2**62, b["end_ms"] or 2**62)
            if lo < hi:
                raise PipelineError(f"{a['symbol']}: runs {a['run_id']} and {b['run_id']} overlap")
    manifests.sort(key=lambda m: (m["symbol"], m["start_ms"] or 0))
    if impulse_cfg is not None:
        for m in manifests:
            impulse_label_run(ml_root, m["run_id"], impulse_cfg, progress=progress)
        method_parts: tuple = (LI.METHOD, to_dict(impulse_cfg), impulse_label_id(impulse_cfg))
        labelled, build_cfg = _impulse_labelled_segments, impulse_cfg
        label_config_id = impulse_label_id(impulse_cfg)
    else:
        for m in manifests:
            label_run(ml_root, m["run_id"], label_cfg, progress=progress)
        method_parts = (to_dict(label_cfg), label_id(label_cfg))
        labelled, build_cfg = _labelled_segments, label_cfg
        label_config_id = label_id(label_cfg)
    dataset_id = stable_hash(
        [(m["run_id"], m["output_digest"]) for m in manifests], *method_parts,
        to_dict(cfg), DATASET_VERSION, code_fingerprint("ml/dataset.py"),
    )

    def segments() -> Iterator[SegmentData]:
        for k, m in enumerate(manifests):
            for seg in labelled(ml_root, m["run_id"], build_cfg):
                # segment ids restart per run; keep them unique inside the dataset
                seg.segment_id += k * 10**9
                yield seg

    provenance = {
        "runs": [
            {k: m[k] for k in ("run_id", "symbol", "exchange", "start_ms", "end_ms",
                               "feature_version", "replay_version", "output_digest")}
            for m in manifests
        ],
        "label_config_id": label_config_id,
        "label_method": LI.METHOD if impulse_cfg is not None else "first_passage",
    }
    dataset = build_dataset(
        segments(), specs_from_manifest(manifests[0]), manifests[0]["config"]["cadence_ms"],
        build_cfg, cfg, ml_root / "sequences" / dataset_id, provenance, force,
    )
    if dataset["samples"]["train"] == 0:
        raise InsufficientDataError(explain_empty_dataset(dataset, manifests))
    return dataset


def explain_empty_dataset(dataset: dict, manifests: list[dict]) -> str:
    """Why a dataset has no training samples, in terms the operator can act on."""
    parts = [
        f"dataset {dataset['dataset_id']} has no training samples "
        f"(train/val/test = {dataset['samples']['train']}/{dataset['samples']['val']}/"
        f"{dataset['samples']['test']}; {dataset['rows']} observations, "
        f"{dataset.get('warm_rows', 0)} warm)."
    ]
    for m in manifests:
        st = m.get("stats") or {}
        if st.get("depth_events_applied") and not st.get("trades_applied"):
            parts.append(
                f"Run {m['run_id']} ({m['symbol']}): {st.get('depth_events_applied', 0)} depth "
                f"events were applied but 0 trades reached the feature engine "
                f"(raw trades seen: {st.get('trades', 0)}). Trade-dependent features are "
                "unavailable; fix the capture (aggTrade on the /market route) and replay again."
            )
    missing = {k: v for k, v in dataset["missing_feature_fraction"].items() if v}
    required = {s["name"] for s in dataset["features"] if s["missing"] == "required"}
    blocking = sorted(k for k, v in missing.items() if k in required and v >= 0.99)
    if blocking:
        parts.append("Required features unavailable in >=99% of warm rows: " + ", ".join(blocking))
    top = sorted(dataset["rejections"].items(), key=lambda kv: -kv[1])[:4]
    if top:
        parts.append("Top rejection reasons: " + ", ".join(f"{k}={v}" for k, v in top))
    return " ".join(parts)
