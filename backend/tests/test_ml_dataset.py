import json
from collections import Counter

import numpy as np
import pytest

from app.ml import labels as L
from app.ml.config import DatasetConfig, LabelConfig
from app.ml.dataset import (
    SegmentData,
    SequenceDataset,
    build_dataset,
    split_samples,
    transform,
    validate_dataset,
    window_samples,
)
from app.ml.feature_schema import LOG, MASK, SLOG, FeatureSpec

SPECS = [FeatureSpec("a"), FeatureSpec("b", LOG), FeatureSpec("c", SLOG, MASK)]
LCFG = LabelConfig(horizons_ms=(1_000, 5_000))
DCFG = DatasetConfig(sequence_length=10, embargo_ms=2_000)


def segment(symbol="BTCUSDT", sid=0, n=2_000, start=1_000_000, seed=1, shift=0.0):
    rng = np.random.default_rng(seed)
    ts = start + 100 * np.arange(n)
    X = np.column_stack([
        np.arange(n) * 0.01 + shift, rng.uniform(0, 5, n), rng.normal(0, 1, n)
    ]).astype(float)
    X[::7, 2] = np.nan
    lab = {h: rng.integers(0, 3, n).astype(np.int8) for h in LCFG.horizons_ms}
    st = {h: np.zeros(n, np.int8) for h in LCFG.horizons_ms}
    return SegmentData(symbol, sid, ts, X, np.ones(n, bool), lab, st)


def build(tmp_path, segs, name="ds", cfg=DCFG):
    return build_dataset(segs, SPECS, 100, LCFG, cfg, tmp_path / name, {})


def test_window_rules_and_rejection_reasons():
    s = segment(n=100)
    row_ok = np.ones(100, bool)
    row_ok[50] = False
    s.labels[5_000][80] = L.NO_LABEL
    s.status[5_000][80] = L.INCOMPLETE
    s.ts[90:] += 100  # one missing grid step
    rej = Counter()
    ends = window_samples(s, row_ok, 100, 5_000, DCFG, rej)
    assert ends.min() == 9
    assert not set(range(50, 60)) & set(ends) and 80 not in ends
    assert not set(range(90, 99)) & set(ends) and 99 in ends
    assert rej == {"insufficient_history": 9, "decision_row_missing_required_feature": 1,
                   "invalid_row_inside_window": 9, "label_incomplete_future_horizon": 1,
                   "time_gap_inside_window": 9}


def test_frozen_windows_are_rejected():
    s = segment(n=40)
    s.X[10:30] = s.X[10]
    rej = Counter()
    ends = window_samples(s, np.ones(40, bool), 100, 5_000, DCFG, rej)
    assert rej["frozen_window_identical_rows"] == 11 and 19 not in ends and 30 in ends


def test_split_is_chronological_purged_and_embargoed():
    ts = np.arange(0, 1_000_000, 100)
    cfg = DatasetConfig(embargo_ms=7_000)
    window, horizon = 9_900, 10_000
    a, b = split_samples(ts, window, horizon, cfg)
    train, val, test = (ts[a == i] for i in (0, 1, 2))
    assert train.max() < val.min() < val.max() < test.min()
    assert train.max() + horizon < b["b1_ms"] <= val.min() - window - 7_000
    assert val.max() + horizon < b["b2_ms"] <= test.min() - window - 7_000
    assert b["purged"] == np.sum(a == -1) > 0


@pytest.mark.parametrize("length", [1, 50, 100, 200])
def test_shapes_order_and_endpoint(tmp_path, length):
    cfg = DatasetConfig(sequence_length=length, embargo_ms=1_000)
    m = build(tmp_path, [segment(n=4_000)], cfg=cfg)
    d = SequenceDataset(tmp_path / "ds", "train")
    x, y = d.materialize(0, 8)
    assert x.shape == (8, length, 4) and y.shape == (8,) and x.dtype == np.float32
    assert m["columns"] == ["a", "b", "c", "c__valid"]
    assert np.all(np.diff(x[0][:, 0]) > 0)  # column a rises with time
    assert np.array_equal(d[3][0], x[3])
    rows = np.load(tmp_path / "ds" / "rows.npz")["ts_ms"]
    assert np.array_equal(rows[d.end_row], d.ts_ms)
    assert validate_dataset(tmp_path / "ds") == []


def test_normalization_is_fitted_on_training_windows_only(tmp_path):
    s = segment()
    m = build(tmp_path, [s], "a")
    b1 = m["split_boundaries"]["b1_ms"]
    changed = segment()
    changed.X[changed.ts >= b1, :2] *= 1000.0  # only validation/test periods change
    build(tmp_path, [changed], "b")
    na = json.loads((tmp_path / "a" / "normalization.json").read_text())
    nb = json.loads((tmp_path / "b" / "normalization.json").read_text())
    assert na["groups"] == nb["groups"]
    train_last = np.load(tmp_path / "a" / "samples_train.npz")["end_row"].max()
    expected = s.X[: train_last + 1, 0].mean()
    assert na["groups"]["BTCUSDT"]["mean"][0] == pytest.approx(expected)
    z = np.load(tmp_path / "a" / "features.npy")[: train_last + 1]
    assert z[:, 0].mean() == pytest.approx(0, abs=1e-5)
    assert z[:, 0].std() == pytest.approx(1, abs=1e-5)
    assert np.array_equal(z[::7, 2], np.zeros(len(z[::7])))
    assert np.array_equal(z[:, 3], (~np.isnan(s.X[: train_last + 1, 2])).astype(np.float32))


def test_multi_symbol_separation_and_per_symbol_scaling(tmp_path):
    segs = [segment("BTCUSDT", 0, seed=1), segment("ETHUSDT", 1, seed=2, shift=5_000.0)]
    m = build(tmp_path, segs)
    assert m["symbols"] == ["BTCUSDT", "ETHUSDT"]
    norm = json.loads((tmp_path / "ds" / "normalization.json").read_text())["groups"]
    assert norm["ETHUSDT"]["mean"][0] - norm["BTCUSDT"]["mean"][0] == pytest.approx(5_000)
    d = SequenceDataset(tmp_path / "ds", "val", symbol="ETHUSDT")
    assert len(d) and set(d.symbol_id) == {1}
    rows = np.load(tmp_path / "ds" / "rows.npz")["symbol_id"]
    assert all(set(rows[e - 9 : e + 1]) == {1} for e in d.end_row[:50])
    assert validate_dataset(tmp_path / "ds") == []


def test_symbol_without_training_data_is_not_normalized_with_future_data(tmp_path):
    m = build(tmp_path, [segment("BTCUSDT", 0),
                         segment("NEWUSDT", 1, n=200, start=1_000_000 + 190_000)])
    assert m["rejections"]["symbol_without_training_data"] > 0
    for split in ("train", "val", "test"):
        assert not len(SequenceDataset(tmp_path / "ds", split, symbol="NEWUSDT"))


def test_manifest_integrity_idempotence_and_tamper_detection(tmp_path):
    first = build(tmp_path, [segment()])
    assert build(tmp_path, [segment(seed=99)]) == first  # same id: not rebuilt
    forced = build_dataset([segment()], SPECS, 100, LCFG, DCFG, tmp_path / "ds", {}, force=True)
    assert forced["files"]["features.npy"] == first["files"]["features.npy"]
    assert not (tmp_path / "ds.tmp").exists()
    X = np.load(tmp_path / "ds" / "features.npy")
    X[0, 0] += 1
    np.save(tmp_path / "ds" / "features.npy", X)
    assert any("checksum" in p for p in validate_dataset(tmp_path / "ds"))


def test_duplicate_segment_is_refused(tmp_path):
    with pytest.raises(ValueError, match="twice"):
        build(tmp_path, [segment(), segment()])


def test_float_residue_is_zeroed_but_real_negatives_are_rejected():
    X = np.zeros((2, 3))
    X[0, 1] = -3e-17
    assert transform(X, SPECS)[0, 1] == 0.0
    X[1, 1] = -0.5
    with pytest.raises(ValueError, match="negative"):
        transform(X, SPECS)


def test_impulse_starts_are_stored_with_the_samples_and_as_an_event_list(tmp_path):
    from app.ml.impulses import impulse_start_code

    segs = [segment(n=1_500), segment(sid=1, n=1_500, start=5_000_000, seed=2)]
    m = build(tmp_path, segs)
    d = tmp_path / "ds"
    ev = np.load(d / "impulses.npz")
    assert "impulses.npz" in m["files"]
    expect = sum(int(np.count_nonzero(impulse_start_code(s.ts, s.labels[h], 100)))
                 for s in segs for h in LCFG.horizons_ms)
    assert len(ev["ts_ms"]) == expect > 0
    assert set(np.unique(ev["direction"])) == {-1, 1}
    for split in ("train", "val", "test"):
        z = np.load(d / f"samples_{split}.npz")
        for name in ("impulse_start", "impulse_start_1000ms", "impulse_start_5000ms"):
            assert z[name].shape == z["label"].shape and set(np.unique(z[name])) <= {-1, 0, 1}
        # a flagged sample's own label is the direction of the flag
        up, down = z["impulse_start"] == 1, z["impulse_start"] == -1
        assert (z["label"][up] == L.UP).all() and (z["label"][down] == L.DOWN).all()
