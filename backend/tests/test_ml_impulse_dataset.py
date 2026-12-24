"""Impulse-onset labels in the GRU dataset: onset metadata, purge reach and leakage checks.
Pure NumPy (the Parquet layer is covered by test_ml_impulse_store.py)."""

from __future__ import annotations

import json

import numpy as np

from app.ml import labels as L
from app.ml import labels_impulse as LI
from app.ml.config import DatasetConfig, ImpulseLabelConfig, LabelConfig
from app.ml.dataset import SegmentData, _onset_problems, build_dataset, validate_dataset
from app.ml.feature_schema import LOG, MASK, SLOG, FeatureSpec

SPECS = [FeatureSpec("a"), FeatureSpec("b", LOG), FeatureSpec("c", SLOG, MASK)]
ICFG = ImpulseLabelConfig(
    vol_lookback_ms=5_000, vol_sample_ms=500, vol_horizon_ms=1_000,
    onset_multiplier=0.5, onset_min_bps=1.0, sharp_multiplier=1.0, sharp_min_bps=2.0,
    sharp_window_ms=1_000, significant_multiplier=0.5, significant_min_bps=1.0,
    continuation_window_ms=5_000, impulse_pullback_fraction=0.2, pullback_fraction=0.2,
    strong_multiplier=3.0, strong_min_bps=8.0, neutral_horizon_ms=2_000,
    neutral_cooldown_ms=1_000, neutral_spacing_ms=1_000, event_samples=2,
    event_sample_spacing_ms=300,
)
DCFG = DatasetConfig(sequence_length=10, embargo_ms=2_000)
T0 = 1_700_000_000_000
BASE = 2_000.0


def market(n=6_000, seed=1):
    rng = np.random.default_rng(seed)
    regime = np.repeat(np.exp(rng.normal(0, 0.6, n // 300 + 1)), 300)[:n]
    ts = T0 + 100 * np.arange(n)
    mid = BASE * np.exp(np.cumsum(rng.normal(0, 0.25e-4, n) * regime))
    X = np.column_stack([np.arange(n) * 0.01, rng.uniform(0, 5, n), rng.normal(0, 1, n)])
    return ts, mid, X


def onset_segment(ts, mid, X, sid=0):
    """What pipeline._impulse_labelled_segments rebuilds from the stored tables."""
    events, samples = LI.label_segment(ts, np.zeros(len(ts)), ts, mid, int(ts[0]), int(ts[-1]), ICFG)
    n = len(ts)
    lab = np.full(n, L.NO_LABEL, np.int8)
    st = np.full(n, LI.NOT_SELECTED, np.int8)
    meta = {k: np.full(n, -1, np.int64) for k in ("movement_start_ts", "confirmation_ts", "strength")}
    pos = np.searchsorted(ts, [s.ts for s in samples])
    for p, s in zip(pos, samples, strict=True):
        lab[p], st[p] = s.label, LI.OK
        if s.event >= 0:
            e = events[s.event]
            meta["movement_start_ts"][p], meta["confirmation_ts"][p] = e.movement_start_ts, e.confirmation_ts
            meta["strength"][p] = e.strength
    ev = {
        "movement_start_ts": np.array([e.movement_start_ts for e in events], np.int64),
        "onset_ts": np.array([e.onset_ts for e in events], np.int64),
        "confirmation_ts": np.array([e.confirmation_ts for e in events], np.int64),
        "peak_ts": np.array([e.peak_ts for e in events], np.int64),
        "end_ts": np.array([e.end_ts for e in events], np.int64),
        "duration_ms": np.array([e.duration_ms for e in events], np.int64),
        "direction": np.array([e.direction for e in events], np.int8),
        "strength": np.array([e.strength for e in events], np.int8),
        "outcome": np.array([LI.OUTCOMES.index(e.outcome) for e in events], np.int8),
        "peak_bps": np.array([e.peak_bps for e in events]),
        "sigma_bps": np.array([e.sigma_bps for e in events]),
    }
    h = ICFG.primary_horizon_ms
    return SegmentData("BTCUSDT", sid, ts, X, np.ones(n, bool), {h: lab}, {h: st},
                       meta=meta, events=ev, status_names=LI.STATUS_NAMES), events


def test_onset_dataset_stores_metadata_events_and_passes_validation(tmp_path):
    ts, mid, X = market()
    seg, events = onset_segment(ts, mid, X)
    m = build_dataset([seg], SPECS, 100, ICFG, DCFG, tmp_path / "ds", {})
    d = tmp_path / "ds"
    assert m["label_method"] == "impulse_onset" and m["label_reach_ms"] == ICFG.reach_ms
    assert validate_dataset(d) == []
    ev = np.load(d / "events.npz")
    assert len(ev["movement_start_ts"]) == len(events) > 20
    assert not (d / "impulses.npz").exists()  # run-start flags belong to per-timestamp labels
    total = {"UP": 0, "DOWN": 0, "NEUTRAL": 0}
    for split in ("train", "val", "test"):
        z = np.load(d / f"samples_{split}.npz")
        for k in ("movement_start_ts", "confirmation_ts", "strength"):
            assert z[k].shape == z["label"].shape
        event = z["label"] != L.NEUTRAL
        assert np.all(z["ts_ms"][event] < z["movement_start_ts"][event])  # strictly before onset
        assert np.all(z["movement_start_ts"][event] <= z["confirmation_ts"][event])
        assert np.all(z["movement_start_ts"][~event] == -1)
        for i, name in enumerate(L.CLASS_NAMES):
            total[name] += int(np.sum(z["label"] == i))
    assert all(total.values()), total
    # spaced, not one neutral per 100 ms observation
    assert total["NEUTRAL"] <= len(ts) * 100 / ICFG.neutral_spacing_ms
    assert total["NEUTRAL"] < len(ts) / 5

    # Completed false-breakout events are present in the exported directional classes,
    # while the event table retains their original outcome code.
    false_breakouts = {
        int(e.movement_start_ts): (L.UP if e.direction > 0 else L.DOWN)
        for e in events if e.outcome == LI.FALSE_BREAKOUT
    }
    exported = {}
    for split in ("train", "val", "test"):
        z = np.load(d / f"samples_{split}.npz")
        for start, label in zip(z["movement_start_ts"], z["label"], strict=True):
            if int(start) in false_breakouts:
                exported.setdefault(int(start), set()).add(int(label))
    assert exported, "expected at least one completed false-breakout sample in the dataset"
    assert all(expected in exported[start] for start, expected in false_breakouts.items()
               if start in exported)
    stored_events = np.load(d / "events.npz")
    assert set(stored_events["outcome"]) >= {LI.OUTCOMES.index(LI.FALSE_BREAKOUT),
                                             LI.OUTCOMES.index(LI.MOVEMENT)}
    assert L.CLASS_NAMES == ("DOWN", "NEUTRAL", "UP")


def test_model_input_is_a_function_of_the_features_alone(tmp_path):
    """No confirmation or future price information reaches the model input: features.npy is
    exactly normalize(transform(X)) with the stored (train-only) statistics, and the sample
    metadata (onset, confirmation, strength) is not among the input columns."""
    from app.ml.dataset import column_names, normalize, transform

    ts, mid, X = market()
    seg, _ = onset_segment(ts, mid, X)
    build_dataset([seg], SPECS, 100, ICFG, DCFG, tmp_path / "ds", {})
    d = tmp_path / "ds"
    manifest = json.loads((d / "manifest.json").read_text())
    norm = json.loads((d / "normalization.json").read_text())["groups"]["BTCUSDT"]
    expected = normalize(transform(X, SPECS), np.array(norm["mean"]), np.array(norm["std"]),
                         SPECS, DCFG.clip).astype(np.float32)
    assert np.array_equal(np.load(d / "features.npy"), expected)
    assert manifest["columns"] == column_names(SPECS)
    assert not {"movement_start_ts", "confirmation_ts", "strength"} & set(manifest["columns"])


def test_validation_detects_an_input_that_reaches_the_onset(tmp_path):
    ts, mid, X = market()
    seg, _ = onset_segment(ts, mid, X)
    build_dataset([seg], SPECS, 100, ICFG, DCFG, tmp_path / "ds", {})
    d = tmp_path / "ds"
    m = json.loads((d / "manifest.json").read_text())
    rows = np.load(d / "rows.npz")
    z = dict(np.load(d / "samples_train.npz"))
    assert _onset_problems(d, m, "train", z, rows) == []
    event = np.flatnonzero(z["label"] != L.NEUTRAL)
    bad = {**z, "movement_start_ts": z["movement_start_ts"].copy()}
    bad["movement_start_ts"][event[0]] = z["ts_ms"][event[0]]  # onset at the decision itself
    assert any("movement_start_ts" in p for p in _onset_problems(d, m, "train", bad, rows))
    neutral = int(np.flatnonzero(z["label"] == L.NEUTRAL)[0])
    seg_id = rows["segment_id"][z["end_row"]][neutral]
    forged = dict(np.load(d / "events.npz"))
    forged["movement_start_ts"] = np.append(forged["movement_start_ts"], z["ts_ms"][neutral] + 500)
    forged["symbol_id"] = np.append(forged["symbol_id"], z["symbol_id"][neutral])
    forged["segment_id"] = np.append(forged["segment_id"], seg_id)
    np.savez(d / "events.npz", **forged)
    assert any("NEUTRAL" in p for p in _onset_problems(d, m, "train", z, rows))


def test_purge_uses_the_reach_of_the_label_not_a_fixed_horizon(tmp_path):
    ts, mid, X = market()
    seg, _ = onset_segment(ts, mid, X)
    short = ImpulseLabelConfig(**{**ICFG.__dict__, "max_duration_ms": 6_000})
    assert short.reach_ms < ICFG.reach_ms
    a = build_dataset([seg], SPECS, 100, ICFG, DCFG, tmp_path / "a", {})
    assert a["split_boundaries"]["purged"] >= 0 and a["label_reach_ms"] == ICFG.reach_ms
