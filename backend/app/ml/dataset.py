"""GRU sequence datasets: window validity, chronological purged splits, train-only
normalization, compact on-disk representation. Pure NumPy.

On disk (one directory per dataset id):
    features.npy      float32 [rows, input_size]  normalized observations, each stored once
    rows.npz          ts_ms, symbol_id, segment_id per row
    samples_<split>.npz   end_row, ts_ms, symbol_id, label, label_<h>ms ...,
                          impulse_start, impulse_start_<h>ms (+1 UP start, -1 DOWN start, 0)
    impulses.npz      ts_ms, symbol_id, segment_id, horizon_ms, direction (every impulse start)
                      [first-passage labels only]
    events.npz        every candidate movement of the build [impulse-onset labels only]
    samples_<split>.npz of an impulse-onset build also hold movement_start_ts, confirmation_ts,
                      strength per sample (-1 for NEUTRAL): sample metadata, never model input
    normalization.json, manifest.json
A sample is features[end_row - L + 1 : end_row + 1] -> [L, input_size]; stacking gives
[batch, L, input_size]. Rows of one segment are contiguous in the file by construction.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from app.ml.config import DATASET_VERSION, DatasetConfig, LabelConfig, to_dict
from app.ml.feature_schema import LOG, MASK, NONE, REQ, SLOG, FeatureSpec, column_names
from app.ml.impulses import impulse_start_code
from app.ml.labels import CLASS_NAMES, NO_LABEL, STATUS_NAMES

SPLITS = ("train", "val", "test")
CHUNK = 100_000
NEUTRAL_CLASS = 1
FLOAT_RESIDUE = 1e-6


@dataclass
class SegmentData:
    """All observations of one replay segment, already cut at ``valid_end``."""

    symbol: str
    segment_id: int
    ts: np.ndarray  # int64, ascending
    X: np.ndarray  # float64 [n, n_features], NaN = missing
    warm: np.ndarray  # bool
    labels: dict[int, np.ndarray]  # horizon -> int8
    status: dict[int, np.ndarray]  # horizon -> int8
    # impulse-onset labels only: per-row sample metadata, this segment's candidate movements,
    # and the names of its status codes (the legacy codes are used when None)
    meta: dict[str, np.ndarray] | None = None
    events: dict[str, np.ndarray] | None = None
    status_names: tuple[str, ...] | None = None


def transform(X: np.ndarray, specs: list[FeatureSpec]) -> np.ndarray:
    out = np.array(X, dtype=np.float64)
    for j, s in enumerate(specs):
        col = out[:, j]
        if s.transform == LOG:
            # running window sums (add/subtract) can leave -1e-17 where the truth is 0
            col = np.where((col < 0) & (col > -FLOAT_RESIDUE), 0.0, col)
            if np.any(col < 0):
                raise ValueError(f"{s.name}: log1p feature has negative values")
            out[:, j] = np.log1p(col)
        elif s.transform == SLOG:
            out[:, j] = np.sign(col) * np.log1p(np.abs(col))
        elif s.transform != NONE:
            raise ValueError(f"unknown transform {s.transform}")
    return out


def window_samples(
    seg: SegmentData,
    row_ok: np.ndarray,
    cadence_ms: int,
    primary: int,
    cfg: DatasetConfig,
    rejections: Counter,
) -> np.ndarray:
    """Indices (within the segment) of rows that end a valid window."""
    L, n = cfg.sequence_length, len(seg.ts)
    if n == 0:
        return np.empty(0, np.int64)
    bad = np.concatenate([[0], np.cumsum(~row_ok)])
    step_bad = np.concatenate([[0, 0], np.cumsum(np.diff(seg.ts) != cadence_ms)])
    same = np.zeros(n, np.bool_)
    if n > 1:
        a, b = seg.X[1:], seg.X[:-1]
        same[1:] = np.all((a == b) | (np.isnan(a) & np.isnan(b)), axis=1)
    same_cum = np.concatenate([[0], np.cumsum(same)])
    candidates = np.flatnonzero((seg.ts // cadence_ms) % cfg.stride == 0)
    status = seg.status[primary]
    good = []
    for i in candidates:
        s = i - L + 1
        if not seg.warm[i]:
            rejections["decision_in_warmup"] += 1
        elif not row_ok[i]:
            rejections["decision_row_missing_required_feature"] += 1
        elif s < 0:
            rejections["insufficient_history"] += 1
        elif step_bad[i + 1] - step_bad[s + 1] > 0:
            rejections["time_gap_inside_window"] += 1
        elif bad[i + 1] - bad[s] > 0:
            rejections["invalid_row_inside_window"] += 1
        elif seg.labels[primary][i] == NO_LABEL:
            rejections[f"label_{(seg.status_names or STATUS_NAMES)[status[i]]}"] += 1
        elif cfg.reject_frozen_windows and L > 1 and same_cum[i + 1] - same_cum[s + 1] == L - 1:
            rejections["frozen_window_identical_rows"] += 1
        else:
            good.append(i)
    return np.asarray(good, np.int64)


def split_samples(
    ts: np.ndarray, window_ms: int, max_horizon_ms: int, cfg: DatasetConfig
) -> tuple[np.ndarray, dict]:
    """Assign each sample 0/1/2 (train/val/test) or -1 (purged/embargoed).

    Boundaries b1, b2 are global timestamps (shared by all symbols). A train or validation
    sample's longest label horizon must end BEFORE the next boundary (purge); a validation
    or test sample's whole input window must start at least ``embargo_ms`` after it.
    """
    assign = np.full(len(ts), -1, np.int8)
    if len(ts) == 0:
        return assign, {"b1_ms": None, "b2_ms": None, "purged": 0}
    ordered = np.sort(ts)
    n = len(ordered)
    b1 = int(ordered[min(n - 1, int(n * cfg.train_fraction))])
    b2 = int(ordered[min(n - 1, int(n * (cfg.train_fraction + cfg.val_fraction)))])
    start, end = ts - window_ms, ts + max_horizon_ms
    assign[end < b1] = 0
    assign[(start >= b1 + cfg.embargo_ms) & (end < b2)] = 1
    assign[start >= b2 + cfg.embargo_ms] = 2
    return assign, {"b1_ms": b1, "b2_ms": b2, "purged": int(np.sum(assign < 0))}


class _Moments:
    """Streaming per-column mean/variance that ignores NaN (Chan et al. merge)."""

    def __init__(self, k: int) -> None:
        self.n, self.mean, self.m2 = np.zeros(k), np.zeros(k), np.zeros(k)

    def add(self, X: np.ndarray) -> None:
        ok = ~np.isnan(X)
        n = ok.sum(axis=0).astype(float)
        mean = np.where(n > 0, np.where(ok, X, 0).sum(axis=0) / np.maximum(n, 1), 0)
        m2 = np.where(ok, (X - mean) ** 2, 0).sum(axis=0)
        total = self.n + n
        d = mean - self.mean
        frac = n / np.maximum(total, 1)
        self.mean = self.mean + d * frac
        self.m2 = self.m2 + m2 + d * d * self.n * frac
        self.n = total

    def result(self) -> tuple[np.ndarray, np.ndarray]:
        std = np.sqrt(self.m2 / np.maximum(self.n, 1))
        scale = np.maximum(np.abs(self.mean), 1.0) * 1e-9
        return self.mean.copy(), np.where(std > scale, std, 1.0)  # constants -> no scaling


def normalize(
    X: np.ndarray, mean: np.ndarray, std: np.ndarray, specs: list[FeatureSpec], clip: float
) -> np.ndarray:
    """z-score with training statistics; missing -> 0 plus an explicit validity column."""
    z = np.clip((X - mean) / std, -clip, clip)
    masks = [(~np.isnan(X[:, j])).astype(np.float64) for j, s in enumerate(specs)
             if s.missing == MASK]
    z = np.nan_to_num(z, nan=0.0)
    return np.column_stack([z, *masks]).astype(np.float32) if masks else z.astype(np.float32)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while block := fh.read(1 << 20):
            h.update(block)
    return h.hexdigest()


def build_dataset(
    segments: Iterable[SegmentData],
    specs: list[FeatureSpec],
    cadence_ms: int,
    label_cfg: LabelConfig,
    cfg: DatasetConfig,
    out_dir: Path,
    provenance: dict,
    force: bool = False,
) -> dict:
    """Stream segments into a dataset directory. Returns the manifest.

    Memory: feature rows go straight to disk; only per-row/per-sample integers are held.
    The directory appears atomically (built in ``<dir>.tmp`` and renamed).
    """
    out_dir = Path(out_dir)
    if (out_dir / "manifest.json").exists() and not force:
        return json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    tmp = out_dir.with_name(out_dir.name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)

    k = len(specs)
    required = np.array([s.missing == REQ for s in specs])
    primary = label_cfg.primary_horizon_ms
    horizons = list(label_cfg.horizons_ms)
    symbols: list[str] = []
    rejections: Counter = Counter()
    per_symbol_rej: dict[str, Counter] = {}
    missing = np.zeros(k)
    warm_total = 0
    row_ts, row_sym, row_seg = [], [], []
    s_end, s_ts, s_sym = [], [], []
    s_lab: dict[int, list] = {h: [] for h in horizons}
    s_imp: dict[int, list] = {h: [] for h in horizons}
    ev_ts, ev_sym, ev_seg, ev_h, ev_dir = [], [], [], [], []
    onset_method = hasattr(label_cfg, "reach_ms")  # impulse-onset labels (method v2)
    s_meta: dict[str, list] = {k: [] for k in ("movement_start_ts", "confirmation_ts", "strength")}
    onset_events: dict[str, list] = {}
    total = 0
    raw_path = tmp / "raw.f64"
    seen: set[tuple[str, int, int]] = set()
    with open(raw_path, "wb") as raw:
        for seg in segments:
            if len(seg.ts) == 0:
                continue
            key = (seg.symbol, seg.segment_id, int(seg.ts[0]))
            if key in seen:
                raise ValueError(f"segment supplied twice: {key}")
            seen.add(key)
            if np.any(np.diff(seg.ts) <= 0):
                raise ValueError("segment timestamps are not strictly increasing")
            if seg.symbol not in symbols:
                symbols.append(seg.symbol)
            sid = symbols.index(seg.symbol)
            T = transform(seg.X, specs)
            row_ok = seg.warm & ~np.isnan(T[:, required]).any(axis=1)
            missing += np.isnan(T[seg.warm]).sum(axis=0)
            warm_total += int(seg.warm.sum())
            rej: Counter = Counter()
            ends = window_samples(seg, row_ok, cadence_ms, primary, cfg, rej)
            rejections.update(rej)
            per_symbol_rej.setdefault(seg.symbol, Counter()).update(rej)
            T.tofile(raw)
            n = len(seg.ts)
            row_ts.append(seg.ts.astype(np.int64))
            row_sym.append(np.full(n, sid, np.int16))
            row_seg.append(np.full(n, seg.segment_id, np.int64))
            s_end.append(ends + total)
            s_ts.append(seg.ts[ends].astype(np.int64))
            s_sym.append(np.full(len(ends), sid, np.int16))
            for h in horizons:
                s_lab[h].append(seg.labels[h][ends])
                if onset_method:
                    continue  # run starts of per-timestamp labels mean nothing for onset labels
                code = impulse_start_code(seg.ts, seg.labels[h], cadence_ms)
                s_imp[h].append(code[ends])
                at = np.flatnonzero(code)  # every impulse start, sampled or not
                ev_ts.append(seg.ts[at].astype(np.int64))
                ev_sym.append(np.full(len(at), sid, np.int16))
                ev_seg.append(np.full(len(at), seg.segment_id, np.int64))
                ev_h.append(np.full(len(at), h, np.int64))
                ev_dir.append(code[at])
            if onset_method:
                if seg.meta is None or seg.events is None:
                    raise ValueError("impulse-onset labels need segment metadata and events")
                for name in s_meta:
                    s_meta[name].append(seg.meta[name][ends])
                n_events = len(seg.events["direction"])
                for name, values in {
                    **seg.events, "symbol_id": np.full(n_events, sid, np.int16),
                    "segment_id": np.full(n_events, seg.segment_id, np.int64),
                }.items():
                    onset_events.setdefault(name, []).append(values)
            total += n

    def cat(parts: list, dtype) -> np.ndarray:
        return np.concatenate(parts).astype(dtype) if parts else np.empty(0, dtype)

    rows_ts, rows_sym = cat(row_ts, np.int64), cat(row_sym, np.int16)
    end, ts, sym = cat(s_end, np.int64), cat(s_ts, np.int64), cat(s_sym, np.int16)
    lab = {h: cat(s_lab[h], np.int8) for h in horizons}
    imp = {h: cat(s_imp[h], np.int8) for h in horizons}
    reach_ms = int(getattr(label_cfg, "reach_ms", 0)) or max(horizons)
    L = cfg.sequence_length
    assign, bounds = split_samples(ts, (L - 1) * cadence_ms, reach_ms, cfg)

    # normalization statistics: unique rows referenced by TRAINING windows only
    cover = np.zeros(total + 1, np.int64)
    train_end = end[assign == 0]
    np.add.at(cover, train_end - L + 1, 1)
    np.add.at(cover, train_end + 1, -1)
    in_train = np.cumsum(cover[:-1]) > 0
    mm = (
        np.memmap(raw_path, dtype=np.float64, mode="r", shape=(total, k))
        if total else np.empty((0, k))
    )
    groups = symbols if cfg.normalization == "per_symbol" else ["*"]
    moments = {g: _Moments(k) for g in groups}
    for a in range(0, total, CHUNK):
        block = np.array(mm[a : a + CHUNK])
        use = in_train[a : a + CHUNK]
        for g in groups:
            m = use if g == "*" else use & (rows_sym[a : a + CHUNK] == symbols.index(g))
            if m.any():
                moments[g].add(block[m])
    stats = {g: moments[g].result() for g in groups if moments[g].n.any()}

    # a symbol without training data cannot be normalized without looking ahead
    usable = np.ones(len(end), np.bool_)
    if cfg.normalization == "per_symbol":
        for i, name in enumerate(symbols):
            if name not in stats:
                drop = (sym == i) & (assign >= 0)
                rejections["symbol_without_training_data"] += int(drop.sum())
                usable &= sym != i

    names = column_names(specs)
    final = np.lib.format.open_memmap(
        tmp / "features.npy", mode="w+", dtype=np.float32, shape=(total, len(names))
    ) if total else None
    for a in range(0, total, CHUNK):
        block = np.array(mm[a : a + CHUNK])
        res = np.zeros((len(block), len(names)), np.float32)
        for i, name in enumerate(symbols):
            m = rows_sym[a : a + CHUNK] == i
            g = name if cfg.normalization == "per_symbol" else "*"
            if m.any() and g in stats:
                res[m] = normalize(block[m], *stats[g], specs, cfg.clip)
        final[a : a + len(block)] = res
    if final is None:
        np.save(tmp / "features.npy", np.empty((0, len(names)), np.float32))
    else:
        final.flush()
    del final, mm
    raw_path.unlink()

    np.savez(tmp / "rows.npz", ts_ms=rows_ts, symbol_id=rows_sym,
             segment_id=cat(row_seg, np.int64))
    counts: dict = {}
    for code, split in enumerate(SPLITS):
        m = (assign == code) & usable
        order = np.lexsort((sym[m], ts[m]))
        arrays = {
            "end_row": end[m][order], "ts_ms": ts[m][order], "symbol_id": sym[m][order],
            "label": lab[primary][m][order],
            **{f"label_{h}ms": lab[h][m][order] for h in horizons},
        }
        if onset_method:
            # label-side metadata (uses future prices): never a model input
            arrays.update({k: cat(v, np.int64)[m][order] for k, v in s_meta.items()})
        else:
            # +1 / -1: this decision starts a run of UP / DOWN labels (0 otherwise)
            arrays["impulse_start"] = imp[primary][m][order]
            arrays.update({f"impulse_start_{h}ms": imp[h][m][order] for h in horizons})
        np.savez(tmp / f"samples_{split}.npz", **arrays)
        counts[split] = _label_counts(arrays, symbols, horizons)

    if onset_method:
        dtypes = {"symbol_id": np.int16, "direction": np.int8, "strength": np.int8,
                  "outcome": np.int8, "peak_bps": np.float64, "sigma_bps": np.float64}
        # every candidate movement of the build, whatever its outcome (outcome = index into
        # app.ml.labels_impulse.OUTCOMES); for display, analysis and leakage checks
        np.savez(tmp / "events.npz", **{
            name: cat(parts, dtypes.get(name, np.int64)) for name, parts in onset_events.items()
        })
    else:
        # every impulse start of the build (not only those that became samples), for display
        # and analysis; direction is +1 (UP) / -1 (DOWN)
        np.savez(tmp / "impulses.npz", ts_ms=cat(ev_ts, np.int64), symbol_id=cat(ev_sym, np.int16),
                 segment_id=cat(ev_seg, np.int64), horizon_ms=cat(ev_h, np.int64),
                 direction=cat(ev_dir, np.int8))

    norm = {
        "method": cfg.normalization,
        "fitted_on": "unique rows referenced by training windows only",
        "clip": cfg.clip,
        "feature_order": [s.name for s in specs],
        "groups": {g: {"mean": m.tolist(), "std": s.tolist()} for g, (m, s) in stats.items()},
    }
    (tmp / "normalization.json").write_text(json.dumps(norm, indent=1), encoding="utf-8")
    warm_rows = max(1, warm_total)  # the share of WARM rows (where every feature is due)
    manifest = {
        "dataset_version": DATASET_VERSION,
        "dataset_id": out_dir.name,
        "cadence_ms": cadence_ms,
        "sequence_length": L,
        "input_size": len(names),
        "columns": names,
        "features": [{"name": s.name, "transform": s.transform, "missing": s.missing}
                     for s in specs],
        "classes": {str(i): n for i, n in enumerate(CLASS_NAMES)},
        "symbols": symbols,
        "label_method": "impulse_onset" if onset_method else "first_passage",
        "label_config": to_dict(label_cfg),
        "label_reach_ms": reach_ms,
        "dataset_config": to_dict(cfg),
        "split_boundaries": bounds,
        "rows": total,
        "warm_rows": warm_total,
        "samples": {s: counts[s]["samples"] for s in SPLITS},
        "label_counts": counts,
        "rejections": dict(rejections),
        "rejections_per_symbol": {s: dict(c) for s, c in per_symbol_rej.items()},
        "missing_feature_fraction": {
            s.name: round(float(missing[j]) / warm_rows, 6) for j, s in enumerate(specs)
        },
        "source_time_range_ms": [int(rows_ts.min()), int(rows_ts.max())] if total else None,
        "provenance": provenance,
        "files": {p.name: _sha256(p) for p in sorted(tmp.iterdir())},
    }
    manifest["warnings"] = _warnings(manifest)
    (tmp / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    shutil.rmtree(out_dir, ignore_errors=True)
    os.replace(tmp, out_dir)
    return manifest


def _label_counts(arrays: dict, symbols: list[str], horizons: list[int]) -> dict:
    def dist(a: np.ndarray) -> dict:
        d = {name: int(np.sum(a == i)) for i, name in enumerate(CLASS_NAMES)}
        d["unlabelled"] = int(np.sum(a == NO_LABEL))
        return d

    return {
        "samples": int(len(arrays["end_row"])),
        "primary": dist(arrays["label"]),
        "per_horizon_ms": {str(h): dist(arrays[f"label_{h}ms"]) for h in horizons},
        "per_symbol": {
            s: dist(arrays["label"][arrays["symbol_id"] == i]) for i, s in enumerate(symbols)
        },
    }


def _warnings(m: dict) -> list[str]:
    out = []
    for split in SPLITS:
        c = m["label_counts"][split]
        if c["samples"] == 0:
            out.append(f"{split} split is empty (not enough data for this embargo/length)")
            continue
        for name in CLASS_NAMES:
            share = c["primary"][name] / c["samples"]
            if share < 0.05:
                out.append(f"label imbalance: {split} {name} share is {share:.1%}")
    return out


class SequenceDataset:
    """Map-style dataset; works directly with ``torch.utils.data.DataLoader`` (items are
    NumPy: x float32 [L, input_size], y int64). Torch is not required to read it."""

    def __init__(self, directory: Path, split: str, symbol: str | None = None,
                 horizon_ms: int | None = None) -> None:
        d = Path(directory)
        self.manifest = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
        self.X = np.load(d / "features.npy", mmap_mode="r")
        z = np.load(d / f"samples_{split}.npz")
        key = "label" if horizon_ms is None else f"label_{horizon_ms}ms"
        keep = z[key] != NO_LABEL
        if symbol is not None:
            keep &= z["symbol_id"] == self.manifest["symbols"].index(symbol)
        self.end_row = z["end_row"][keep]
        self.y = z[key][keep].astype(np.int64)
        self.ts_ms = z["ts_ms"][keep]
        self.symbol_id = z["symbol_id"][keep].astype(np.int64)
        self.L = self.manifest["sequence_length"]

    def __len__(self) -> int:
        return len(self.end_row)

    def __getitem__(self, i: int) -> tuple[np.ndarray, np.int64]:
        e = int(self.end_row[i])
        return np.array(self.X[e - self.L + 1 : e + 1]), self.y[i]

    def materialize(self, start: int = 0, stop: int | None = None):
        """(x [N, L, input_size], y [N]) for a slice of samples."""
        ends = self.end_row[start:stop]
        idx = ends[:, None] + np.arange(-self.L + 1, 1)[None, :]
        return np.asarray(self.X[idx.ravel()]).reshape(len(ends), self.L, -1), self.y[start:stop]


def _onset_problems(d: Path, m: dict, split: str, z, rows) -> list[str]:
    """Leakage checks specific to impulse-onset labels."""
    out: list[str] = []
    ts, label = z["ts_ms"], z["label"]
    event = label != NEUTRAL_CLASS
    if np.any(ts[event] >= z["movement_start_ts"][event]):
        out.append(f"leakage: {split}: an input sequence ends at or after movement_start_ts")
    if np.any(z["movement_start_ts"][event] > z["confirmation_ts"][event]):
        out.append(f"{split}: movement_start_ts is after confirmation_ts")
    if np.any((z["movement_start_ts"][~event] != -1) | (z["confirmation_ts"][~event] != -1)):
        out.append(f"{split}: a NEUTRAL sample carries movement timestamps")
    ev = np.load(d / "events.npz")
    horizon = m["label_config"]["neutral_horizon_ms"]
    seg = rows["segment_id"][z["end_row"]]
    for sym, sid in {(int(a), int(b)) for a, b in zip(z["symbol_id"], seg, strict=True)}:
        starts = np.sort(ev["movement_start_ts"][(ev["symbol_id"] == sym) & (ev["segment_id"] == sid)])
        pick = ~event & (z["symbol_id"] == sym) & (seg == sid)
        a = np.searchsorted(starts, ts[pick], side="right")
        b = np.searchsorted(starts, ts[pick] + horizon, side="right")
        if np.any(b > a):
            out.append(f"{split}: a NEUTRAL sample has a candidate movement start within "
                       f"{horizon} ms after it")
    return out


def validate_dataset(directory: Path) -> list[str]:
    """Integrity and leakage checks of a built dataset. Returns problems (empty = ok)."""
    d = Path(directory)
    problems: list[str] = []
    try:
        m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"unreadable manifest: {exc}"]
    for name, digest in m["files"].items():
        if not (d / name).exists() or _sha256(d / name) != digest:
            problems.append(f"{name}: missing or checksum mismatch")
    if problems:
        return problems
    X = np.load(d / "features.npy", mmap_mode="r")
    if X.shape != (m["rows"], m["input_size"]):
        problems.append(f"features.npy shape {X.shape} does not match the manifest")
        return problems
    for a in range(0, len(X), CHUNK):
        if not np.isfinite(X[a : a + CHUNK]).all():
            problems.append("features.npy contains non-finite values")
            break
    rows = np.load(d / "rows.npz")
    L, cad = m["sequence_length"], m["cadence_ms"]
    max_h = m.get("label_reach_ms") or max(m["label_config"]["horizons_ms"])
    emb = m["dataset_config"]["embargo_ms"]
    extents = {}
    for split in SPLITS:
        z = np.load(d / f"samples_{split}.npz")
        end = z["end_row"]
        if len(end) == 0:
            continue
        s = end - L + 1
        if s.min() < 0 or end.max() >= m["rows"]:
            problems.append(f"{split}: window index out of range")
            continue
        for key, col in (("symbol", "symbol_id"), ("segment", "segment_id")):
            if np.any(rows[col][s] != rows[col][end]):
                problems.append(f"{split}: a window crosses a {key} boundary")
        if np.any(rows["ts_ms"][end] - rows["ts_ms"][s] != (L - 1) * cad):
            problems.append(f"{split}: a window is not contiguous in time")
        if np.any(rows["ts_ms"][end] != z["ts_ms"]):
            problems.append(f"{split}: decision time differs from the last observation")
        if np.any(np.diff(z["ts_ms"]) < 0):
            problems.append(f"{split}: samples are not chronological")
        if not np.isin(z["label"], (0, 1, 2)).all():
            problems.append(f"{split}: unexpected label value")
        extents[split] = (int(rows["ts_ms"][s].min()), int(z["ts_ms"].max()))
        if m.get("label_method") == "impulse_onset":
            problems += _onset_problems(d, m, split, z, rows)
    present = [s for s in SPLITS if s in extents]
    for a, b in zip(present, present[1:], strict=False):
        if extents[a][1] + max_h + emb > extents[b][0] or math.isnan(extents[b][0]):
            problems.append(f"leakage: {a} labels reach within the embargo of {b} windows")
    return problems
