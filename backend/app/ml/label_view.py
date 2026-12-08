"""Read-only queries over labelled replay runs, for the label explorer UI.

Nothing here computes or changes a label: values are what ``labels`` stored. Mid-path
points after a segment's ``valid_end_ms`` are never returned.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np

from app.ml import impulse_view as IV
from app.ml import labels as L
from app.ml import labels_impulse as LI
from app.ml.config import ConfigError, impulse_config_from
from app.ml.impulses import DIRECTIONS, start_mask
from app.ml.pipeline import load_manifest, specs_from_manifest
from app.ml.store import (
    IMPULSE_EVENT_SCHEMA,
    IMPULSE_SAMPLE_SCHEMA,
    HOUR_MS,
    LABEL_SCHEMA,
    PATH_SCHEMA,
    SEGMENT_SCHEMA,
    feature_schema_pa,
    hour_dir,
    read_columns,
    run_dir,
)

ID_RE = re.compile(r"^[0-9a-f]{16}$")
KINDS = ("UP", "DOWN", "NEUTRAL", "AMBIGUOUS", "UNLABELLED")
MAX_WINDOW_MS = HOUR_MS * 2
SIMULATED_MARKER = "SIMULATED"
# a few inputs shown next to a decision, so the label can be compared with what was seen
SHOWN_FEATURES = (
    "spread_bps", "obi_1", "obi_5", "ofi_scaled_5000", "delta_ratio_5000",
    "momentum_bps", "rvol_bps_5000",
)


def _finite(v):
    """JSON has no NaN: values that were never computed are reported as null."""
    return None if isinstance(v, float) and not math.isfinite(v) else v


class NotFound(LookupError):
    pass


class BadRequest(ValueError):
    pass


@dataclass(frozen=True)
class _Index:
    ts: np.ndarray
    label: np.ndarray
    status: np.ndarray
    file: np.ndarray
    files: tuple[Path, ...]


def _label_dir(ml: Path, run_id: str, label_id: str) -> tuple[dict, Path, dict]:
    if not (ID_RE.fullmatch(run_id) and ID_RE.fullmatch(label_id)):
        raise BadRequest("invalid run or label id")
    try:
        manifest = load_manifest(ml, run_id)
    except RuntimeError as exc:
        raise NotFound(str(exc)) from exc
    base = run_dir(ml, "movement_labels", manifest["exchange"], manifest["symbol"], run_id)
    base = base / f"labels={label_id}"
    if not (base / "summary.json").exists():
        raise NotFound("no labels with that id for this run")
    summary = json.loads((base / "summary.json").read_text(encoding="utf-8"))
    return manifest, base, summary


@lru_cache(maxsize=8)
def _index(base: Path, horizon: int, stamp: int) -> _Index:
    files = tuple(sorted(base.rglob("part.parquet")))
    parts: list[tuple] = []
    for i, f in enumerate(files):
        c = read_columns(f, LABEL_SCHEMA, ["decision_ts_ms", "horizon_ms", "label", "status"])
        m = np.asarray(c["horizon_ms"], np.int64) == horizon
        if m.any():
            parts.append((
                np.asarray(c["decision_ts_ms"], np.int64)[m],
                np.asarray(c["label"], np.int8)[m],
                np.asarray(c["status"], np.int8)[m],
                np.full(int(m.sum()), i, np.int32),
            ))
    if not parts:
        empty = np.empty(0, np.int64)
        return _Index(empty, empty, empty, empty, files)
    ts, label, status, file = (np.concatenate([p[j] for p in parts]) for j in range(4))
    order = np.argsort(ts, kind="stable")
    return _Index(ts[order], label[order], status[order], file[order], files)


def _get_index(base: Path, summary: dict, horizon: int) -> _Index:
    if horizon not in summary["config"]["horizons_ms"]:
        raise BadRequest(f"horizon must be one of {summary['config']['horizons_ms']}")
    return _index(base, horizon, (base / "summary.json").stat().st_mtime_ns)


def list_label_sets(data_dir: Path) -> dict:
    ml = Path(data_dir) / "ml"
    sets = []
    pattern = "movement_labels/exchange=*/symbol=*/run=*/labels=*/summary.json"
    for p in ml.glob(pattern):
        s = json.loads(p.read_text(encoding="utf-8"))
        try:
            manifest, base, _ = _label_dir(ml, s["run_id"], s["label_config_id"])
        except (NotFound, BadRequest):
            continue
        idx = _get_index(base, s, s["config"]["primary_horizon_ms"])
        if not len(idx.ts):
            continue
        sets.append({
            "run_id": s["run_id"], "label_id": s["label_config_id"], "symbol": s["symbol"],
            "exchange": manifest["exchange"], "config": s["config"],
            "per_horizon_ms": s["per_horizon_ms"], "segments": s["segments"],
            "cadence_ms": manifest["config"]["cadence_ms"],
            "first_ts_ms": int(idx.ts[0]), "last_ts_ms": int(idx.ts[-1]),
            "created_ns": p.stat().st_mtime_ns,
        })
    sets.sort(key=lambda s: -s.pop("created_ns"))
    return {
        "sets": sets, "impulse_sets": _impulse_sets(ml),
        "simulated": (Path(data_dir) / "raw" / SIMULATED_MARKER).exists(),
    }


def _hours(lo: int, hi: int) -> list[int]:
    return list(range(lo - lo % HOUR_MS, hi + 1, HOUR_MS))


def mid_path(ml: Path, manifest: dict, lo: int, hi: int) -> list[tuple[int, int, float]]:
    """(segment_id, ts, mid) in [lo, hi], cut at each segment's valid end."""
    args = (manifest["exchange"], manifest["symbol"], manifest["run_id"])
    ends: dict[int, int] = {}
    for f in run_dir(ml, "segments", *args).rglob("part.parquet"):
        c = read_columns(f, SEGMENT_SCHEMA)
        ends.update(zip(c["segment_id"], c["valid_end_ms"], strict=True))
    root = run_dir(ml, "mid_path", *args)
    out: list[tuple[int, int, float]] = []
    for h in _hours(lo, hi):
        f = root / hour_dir(h) / "part.parquet"
        if not f.exists():
            continue
        c = read_columns(f, PATH_SCHEMA)
        out.extend(
            (s, t, m)
            for s, t, m in zip(c["segment_id"], c["ts_ms"], c["mid"], strict=True)
            if lo <= t <= hi and t <= ends.get(s, -1)
        )
    out.sort(key=lambda r: r[1])
    return out


def _thin(path: list[tuple], lo: int, hi: int, buckets: int) -> list[list]:
    """Keep first, lowest, highest and last point of each time bucket and segment, so that
    thinning never hides a spike that touched a barrier."""
    if len(path) <= buckets * 4:
        return [[t, m, s] for s, t, m in path]
    width = max(1, (hi - lo) // buckets + 1)
    groups: dict[tuple, list] = {}
    for s, t, m in path:
        groups.setdefault((s, (t - lo) // width), []).append((t, m, s))
    out: list = []
    for g in groups.values():
        keep = {0, len(g) - 1, min(range(len(g)), key=lambda i: g[i][1]),
                max(range(len(g)), key=lambda i: g[i][1])}
        out.extend(list(g[i]) for i in sorted(keep))
    out.sort(key=lambda r: r[0])
    return out


def timeline(
    data_dir: Path, run_id: str, label_id: str, horizon: int, start_ms: int, window_ms: int,
    buckets: int = 300,
) -> dict:
    if not (1_000 <= window_ms <= MAX_WINDOW_MS and 10 <= buckets <= 1_000):
        raise BadRequest("window must be 1 s to 2 h and buckets 10 to 1000")
    ml = Path(data_dir) / "ml"
    manifest, base, summary = _label_dir(ml, run_id, label_id)
    idx = _get_index(base, summary, horizon)
    end = start_ms + window_ms
    a, b = np.searchsorted(idx.ts, [start_ms, end])
    ts, label, status = idx.ts[a:b], idx.label[a:b], idx.status[a:b]
    width = max(manifest["config"]["cadence_ms"], -(-window_ms // buckets))
    n = -(-window_ms // width)
    slot = (ts - start_ms) // width
    counts = {
        "UP": label == L.UP, "NEUTRAL": label == L.NEUTRAL, "DOWN": label == L.DOWN,
        "UNLABELLED": status != L.OK,
    }
    return {
        "start_ms": start_ms, "end_ms": end, "bucket_ms": int(width),
        "path": _thin(mid_path(ml, manifest, start_ms, end), start_ms, end, 600),
        "counts": {
            k: np.bincount(slot[m], minlength=n)[:n].astype(int).tolist()
            for k, m in counts.items()
        },
        "decisions": int(b - a),
        "impulses": _impulses(idx, manifest["config"]["cadence_ms"], horizon, start_ms, end),
    }


def _impulses(idx: _Index, cadence_ms: int, horizon: int, lo: int, hi: int) -> list[dict]:
    """Stored impulse starts in [lo, hi): [{ts_ms, direction, price}], ascending.

    A start is the first decision of a run of UP (or DOWN) labels, as ``find`` defines an
    episode. ``price`` is the stored decision mid, i.e. the mid in force at ``ts_ms``.
    """
    found: list[tuple[int, str, int]] = []
    for kind, name in DIRECTIONS.items():
        hit = np.flatnonzero(start_mask(idx.ts, idx.label, cadence_ms, kind))
        hit = hit[(idx.ts[hit] >= lo) & (idx.ts[hit] < hi)]
        found += [(int(idx.ts[i]), name, int(idx.file[i])) for i in hit]
    if not found:
        return []
    wanted = {(t, f) for t, _, f in found}
    mids: dict[int, float | None] = {}
    for f in {f for _, f in wanted}:
        c = read_columns(idx.files[f], LABEL_SCHEMA, ["decision_ts_ms", "horizon_ms", "decision_mid"])
        for t, h, m in zip(c["decision_ts_ms"], c["horizon_ms"], c["decision_mid"], strict=True):
            if h == horizon and (t, f) in wanted:
                mids[t] = _finite(m)
    return [
        {"ts_ms": t, "direction": name, "price": mids.get(t)}
        for t, name, _ in sorted(found)
        if mids.get(t) is not None
    ]


# ------------------------------------------------------- impulse onset labels (method v2)


def _impulse_dir(ml: Path, run_id: str, label_id: str) -> tuple[dict, Path, dict]:
    if not (ID_RE.fullmatch(run_id) and ID_RE.fullmatch(label_id)):
        raise BadRequest("invalid run or label id")
    try:
        manifest = load_manifest(ml, run_id)
    except RuntimeError as exc:
        raise NotFound(str(exc)) from exc
    base = run_dir(ml, "impulse_labels", manifest["exchange"], manifest["symbol"], run_id)
    base = base / f"labels={label_id}"
    if not (base / "summary.json").exists():
        raise NotFound("no impulse labels with that id for this run")
    return manifest, base, json.loads((base / "summary.json").read_text(encoding="utf-8"))


@dataclass(frozen=True)
class _ImpulseTables:
    events: list[dict]  # every candidate movement, by movement_start_ts
    sample_ts: np.ndarray
    sample_label: np.ndarray
    samples: list[dict]


@lru_cache(maxsize=8)
def _impulse_tables(base: Path, stamp: int) -> _ImpulseTables:
    events: list[dict] = []
    for f in sorted((base / "events").rglob("part.parquet")):
        c = read_columns(f, IMPULSE_EVENT_SCHEMA)
        events += [
            {k: _finite(v) if isinstance(v, float) else v for k, v in zip(c, row, strict=True)}
            for row in zip(*c.values(), strict=True)
        ]
    events.sort(key=lambda e: (e["movement_start_ts"], -e["direction"]))
    samples: list[dict] = []
    for f in sorted((base / "samples").rglob("part.parquet")):
        c = read_columns(f, IMPULSE_SAMPLE_SCHEMA)
        samples += [
            {k: _finite(v) if isinstance(v, float) else v for k, v in zip(c, row, strict=True)}
            for row in zip(*c.values(), strict=True)
        ]
    samples.sort(key=lambda r: r["decision_ts_ms"])
    return _ImpulseTables(
        events,
        np.asarray([r["decision_ts_ms"] for r in samples], np.int64),
        np.asarray([r["label"] for r in samples], np.int8),
        samples,
    )


def _get_impulse(base: Path) -> _ImpulseTables:
    return _impulse_tables(base, (base / "summary.json").stat().st_mtime_ns)


def _impulse_sets(ml: Path) -> list[dict]:
    out = []
    for p in ml.glob("impulse_labels/exchange=*/symbol=*/run=*/labels=*/summary.json"):
        s = json.loads(p.read_text(encoding="utf-8"))
        try:
            manifest, base, _ = _impulse_dir(ml, s["run_id"], s["label_config_id"])
        except (NotFound, BadRequest):
            continue
        t = _get_impulse(base)
        stamps = [*t.sample_ts.tolist(), *[e["movement_start_ts"] for e in t.events]]
        if not stamps:
            continue
        out.append({
            "method": LI.METHOD, "run_id": s["run_id"], "label_id": s["label_config_id"],
            "symbol": s["symbol"], "exchange": manifest["exchange"], "config": s["config"],
            "outcomes": s["outcomes"], "movements_by_strength": s["movements_by_strength"],
            "samples": s["samples"], "segments": s["segments"],
            "cadence_ms": manifest["config"]["cadence_ms"],
            "first_ts_ms": min(stamps), "last_ts_ms": max(stamps),
            "created_ns": p.stat().st_mtime_ns,
        })
    out.sort(key=lambda s: -s.pop("created_ns"))
    return out


def _check_window(window_ms: int, buckets: int) -> None:
    if not (1_000 <= window_ms <= MAX_WINDOW_MS and 10 <= buckets <= 1_000):
        raise BadRequest("window must be 1 s to 2 h and buckets 10 to 1000")


def impulse_timeline(
    data_dir: Path, run_id: str, label_id: str, start_ms: int, window_ms: int, buckets: int = 300,
) -> dict:
    """Price path, candidate movements (onset / confirmation / peak) and stored decisions."""
    _check_window(window_ms, buckets)
    ml = Path(data_dir) / "ml"
    manifest, base, _ = _impulse_dir(ml, run_id, label_id)
    t = _get_impulse(base)
    end = start_ms + window_ms
    width = max(manifest["config"]["cadence_ms"], -(-window_ms // buckets))
    a, b = np.searchsorted(t.sample_ts, [start_ms, end])
    return {
        "method": LI.METHOD, "start_ms": start_ms, "end_ms": end, "bucket_ms": int(width),
        "path": _thin(mid_path(ml, manifest, start_ms, end), start_ms, end, 600),
        "counts": IV.bucket_counts(t.sample_ts, t.sample_label, start_ms, end, int(width)),
        "decisions": int(b - a),
        "events": [IV.event_dict(e) for e in IV.events_in_window(t.events, start_ms, end)],
    }


def impulse_find(
    data_dir: Path, run_id: str, label_id: str, kind: str, direction: str, ts_ms: int,
) -> dict:
    ml = Path(data_dir) / "ml"
    _, base, _ = _impulse_dir(ml, run_id, label_id)
    t = _get_impulse(base)
    try:
        return IV.find(kind, direction, ts_ms, t.events, t.sample_ts, t.sample_label)
    except ValueError as exc:
        raise BadRequest(str(exc)) from exc


def impulse_event(
    data_dir: Path, run_id: str, label_id: str, ts_ms: int, context_ms: int = 20_000,
) -> dict:
    """One candidate movement (the one starting nearest ``ts_ms``) with the price around it,
    its decisions, the levels that defined it, and what the model could see before it."""
    if not 1_000 <= context_ms <= 120_000:
        raise BadRequest("context must be 1 s to 120 s")
    ml = Path(data_dir) / "ml"
    manifest, base, _ = _impulse_dir(ml, run_id, label_id)
    t = _get_impulse(base)
    e = IV.nearest_event(t.events, ts_ms)
    if e is None:
        raise NotFound("this label set has no candidate movements")
    tail = max(5_000, (e["end_ts"] - e["movement_start_ts"]) // 4)
    lo, hi = e["movement_start_ts"] - context_ms, e["end_ts"] + tail
    path = [[ts, m] for s, ts, m in mid_path(ml, manifest, lo, hi) if s == e["segment_id"]]
    mine = [r for r in t.samples if r["event_id"] == e["event_id"]]
    first = mine[0] if mine else None
    before = [r for r in t.samples if r["decision_ts_ms"] < e["movement_start_ts"]]
    probe = first or (before[-1] if before else None)
    sign = 1 if e["direction"] > 0 else -1
    o = e["origin_price"]
    level = lambda bps: o * (1 + sign * bps / 1e4)  # noqa: E731
    starts = [x["movement_start_ts"] for x in t.events]
    i = starts.index(e["movement_start_ts"])
    return {
        "event": IV.event_dict(e), "start_ms": lo, "end_ms": hi, "path": path,
        "cadence_ms": manifest["config"]["cadence_ms"],
        "levels": {
            "origin": o, "onset": level(e["onset_bps"]), "sharp": level(e["sharp_bps"]),
            "confirm": level(e["confirm_bps"]), "strong": level(e["strong_bps"]),
        },
        "decisions": [
            {"ts_ms": r["decision_ts_ms"], "label_name": r["label_name"], "role": r["role"],
             "lead_ms": r["lead_ms"], "decision_mid": r["decision_mid"]}
            for r in mine
        ],
        "inputs": _feature_row(ml, manifest, probe["decision_ts_ms"]) if probe else None,
        "inputs_ts_ms": probe["decision_ts_ms"] if probe else None,
        "prev_ts": starts[i - 1] if i > 0 else None,
        "next_ts": starts[i + 1] if i + 1 < len(starts) else None,
    }


def _segments(ml: Path, manifest: dict) -> dict[int, dict]:
    segs: dict[int, dict] = {}
    for f in run_dir(ml, "segments", manifest["exchange"], manifest["symbol"],
                     manifest["run_id"]).rglob("part.parquet"):
        c = read_columns(f, SEGMENT_SCHEMA)
        for i, sid in enumerate(c["segment_id"]):
            segs[sid] = {"start_ms": c["start_ms"][i], "ready_ms": c["ready_ms"][i],
                         "valid_end_ms": c["valid_end_ms"][i]}
    return segs


def impulse_preview(
    data_dir: Path, run_id: str, start_ms: int, window_ms: int, overrides: dict,
) -> dict:
    """Detect movements on the stored price path with parameters chosen now, to compare
    configurations. Reads the run's mid path only; stores and changes nothing."""
    if not 1_000 <= window_ms <= IV.MAX_PREVIEW_MS:
        raise BadRequest("preview window must be 1 s to 30 min")
    try:
        cfg = impulse_config_from(overrides)
    except ConfigError as exc:
        raise BadRequest(str(exc)) from exc
    if not ID_RE.fullmatch(run_id):
        raise BadRequest("invalid run id")
    ml = Path(data_dir) / "ml"
    try:
        manifest = load_manifest(ml, run_id)
    except RuntimeError as exc:
        raise NotFound(str(exc)) from exc
    end = start_ms + window_ms
    rows = mid_path(ml, manifest, start_ms - cfg.vol_lookback_ms, end + cfg.reach_ms)
    grouped: dict[int, tuple[list, list]] = {}
    for sid, ts, mid in rows:
        g = grouped.setdefault(sid, ([], []))
        g[0].append(ts)
        g[1].append(mid)
    paths = {sid: (np.asarray(a, np.int64), np.asarray(b, np.float64))
             for sid, (a, b) in grouped.items()}
    out = IV.preview(paths, _segments(ml, manifest), cfg, start_ms, end,
                     manifest["config"]["cadence_ms"], manifest["config"]["warmup_ms"])
    out["config"] = {k: getattr(cfg, k) for k in cfg.__dataclass_fields__}
    out["start_ms"], out["end_ms"] = start_ms, end
    return out


def _mask(idx: _Index, kind: str) -> np.ndarray:
    if kind == "AMBIGUOUS":
        return idx.status == L.AMBIGUOUS
    if kind == "UNLABELLED":
        return idx.status != L.OK
    return idx.label == L.CLASS_NAMES.index(kind)


def find(
    data_dir: Path, run_id: str, label_id: str, horizon: int, kind: str, ts_ms: int,
    direction: str = "next",
) -> dict:
    """The next / previous *episode* of a label: the first decision of the following run of
    that kind (stepping 100 ms at a time through one move would be useless)."""
    if kind not in KINDS or direction not in ("next", "prev"):
        raise BadRequest(f"kind must be one of {KINDS}, direction next or prev")
    ml = Path(data_dir) / "ml"
    manifest, base, summary = _label_dir(ml, run_id, label_id)
    idx = _get_index(base, summary, horizon)
    mask = _mask(idx, kind)
    cadence = manifest["config"]["cadence_ms"]
    previous = np.concatenate([[False], mask[:-1] & (np.diff(idx.ts) == cadence)])
    starts = idx.ts[mask & ~previous]
    if direction == "next":
        i = int(np.searchsorted(starts, ts_ms, side="right"))
    else:
        i = int(np.searchsorted(starts, ts_ms, side="left")) - 1
    found = int(starts[i]) if 0 <= i < len(starts) else None
    return {"ts_ms": found, "episodes": int(len(starts)),
            "position": i + 1 if found is not None else None}


def _label_rows(files: tuple[Path, ...], file_ids: set[int], ts: int) -> dict[int, dict]:
    rows: dict[int, dict] = {}
    for i in file_ids:
        c = read_columns(files[i], LABEL_SCHEMA)
        for k in np.flatnonzero(np.asarray(c["decision_ts_ms"], np.int64) == ts):
            row = {name: _finite(values[k]) for name, values in c.items()}
            row["status_name"] = L.STATUS_NAMES[row["status"]]
            rows[row["horizon_ms"]] = row
    return rows


def _feature_row(ml: Path, manifest: dict, ts: int) -> dict | None:
    specs = specs_from_manifest(manifest)
    schema = feature_schema_pa(specs)
    names = [f"f_{s.name}" for s in specs if s.name in SHOWN_FEATURES]
    root = run_dir(ml, "features", manifest["exchange"], manifest["symbol"], manifest["run_id"])
    for h in (ts, ts + HOUR_MS):  # a row may be committed with the following source hour
        f = root / hour_dir(h) / "part.parquet"
        if not f.exists():
            continue
        c = read_columns(f, schema, ["ts_ms", "spread_bps", "quality_flags", *names])
        hit = np.flatnonzero(np.asarray(c["ts_ms"], np.int64) == ts)
        if len(hit):
            k = hit[0]
            values = {n.removeprefix("f_"): _finite(c[n][k]) for n in names}
            values["spread_bps"] = _finite(c["spread_bps"][k])
            return {"values": values, "flags": c["quality_flags"][k]}
    return None


def detail(
    data_dir: Path, run_id: str, label_id: str, horizon: int, ts_ms: int,
    context_ms: int = 20_000,
) -> dict:
    """Everything about the decision nearest to ``ts_ms``."""
    if not 1_000 <= context_ms <= 600_000:
        raise BadRequest("context must be 1 s to 10 min")
    ml = Path(data_dir) / "ml"
    manifest, base, summary = _label_dir(ml, run_id, label_id)
    idx = _get_index(base, summary, horizon)
    if not len(idx.ts):
        raise NotFound("this label set is empty")
    i = int(np.searchsorted(idx.ts, ts_ms))
    near = [j for j in (i - 1, i) if 0 <= j < len(idx.ts)]
    j = min(near, key=lambda k: abs(int(idx.ts[k]) - ts_ms))
    ts = int(idx.ts[j])
    horizons = summary["config"]["horizons_ms"]
    # all horizons of one decision are stored in the same file
    rows = _label_rows(idx.files, {int(idx.file[j])}, ts)
    segment = rows[horizon]["segment_id"]
    path = mid_path(ml, manifest, ts - context_ms, ts + max(horizons) + 2_000)
    # include the price in force at the left edge, and only this decision's segment
    return {
        "ts_ms": ts, "horizon_ms": horizon, "context_ms": context_ms,
        "segment_id": segment, "cadence_ms": manifest["config"]["cadence_ms"],
        "path": [[t, m] for s, t, m in path if s == segment],
        "horizons": [rows[h] for h in horizons if h in rows],
        "inputs": _feature_row(ml, manifest, ts),
    }
