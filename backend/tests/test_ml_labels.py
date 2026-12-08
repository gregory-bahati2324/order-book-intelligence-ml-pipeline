import math

import numpy as np
import pytest

from app.ml import labels as L
from app.ml.config import ConfigError, LabelConfig


def cfg(**kw) -> LabelConfig:
    base = {"horizons_ms": (5_000,), "primary_horizon_ms": 5_000, "vol_lookback_ms": 10_000,
            "up_multiplier": 1.0, "down_multiplier": 1.0, "min_move_bps": 10.0}
    return LabelConfig(**{**base, **kw})


def run(future, c=None, t=20_000, valid_end=60_000, spread=0.1, past=None):
    """Flat past at 100.0 (or ``past``), then (offset_ms, mid) points after the decision."""
    past = past or [(i * 100, 100.0) for i in range(0, t // 100 + 1)]
    pts = past + [(t + o, m) for o, m in future] + [(valid_end, future[-1][1] if future else 100.0)]
    ts = np.array([p[0] for p in pts], np.int64)
    mid = np.array([p[1] for p in pts])
    r = L.label_segment(np.array([t]), np.array([spread]), ts, mid, 0, valid_end, 5_000,
                        c or cfg())
    return {k: v[0] for k, v in r.items()}


def test_up_down_neutral():
    up = run([(1_000, 100.05), (2_000, 100.2), (3_000, 99.0)])
    assert up["label"] == L.UP and up["time_to_move_ms"] == 2_000
    assert up["first_upper_cross_ms"] == 22_000 and up["first_lower_cross_ms"] == 23_000
    assert up["future_max"] == 100.2 and up["future_min"] == 99.0
    assert up["mfe_bps"] == pytest.approx(20) and up["mae_bps"] == pytest.approx(100)
    down = run([(1_500, 99.8)])
    assert down["label"] == L.DOWN and down["time_to_move_ms"] == 1_500
    assert down["mfe_bps"] == pytest.approx(20) and down["realized_move_bps"] == pytest.approx(-20)
    flat = run([(1_000, 100.05), (2_000, 99.95)])
    assert flat["label"] == L.NEUTRAL and flat["time_to_move_ms"] == -1


def test_barrier_touch_counts_and_horizon_end_is_inclusive():
    assert run([(5_000, 100.1)])["label"] == L.UP
    assert run([(5_001, 100.5)])["label"] == L.NEUTRAL  # beyond the horizon


def test_movement_that_started_before_the_decision_is_not_labelled():
    past = [(i * 100, 100.0) for i in range(0, 195)] + [(19_500, 100.5), (20_000, 100.5)]
    r = run([(1_000, 100.5)], past=past)
    assert r["decision_mid"] == 100.5 and r["label"] == L.NEUTRAL


def test_ambiguous_crossing_is_dropped_or_neutral():
    future = [(1_010, 100.3), (1_060, 99.7)]  # both inside one 100 ms bucket
    dropped = run(future)
    assert dropped["label"] == L.NO_LABEL and dropped["status"] == L.AMBIGUOUS
    neutral = run(future, cfg(ambiguity_policy="neutral"))
    assert neutral["label"] == L.NEUTRAL and neutral["ambiguous"]
    resolved = run([(1_000, 100.3), (1_200, 99.7)])
    assert resolved["label"] == L.UP and not resolved["ambiguous"]


def test_incomplete_horizon_is_rejected():
    r = run([(1_000, 101.0)], valid_end=24_999)
    assert r["label"] == L.NO_LABEL and r["status"] == L.INCOMPLETE


def test_data_after_valid_end_is_ignored():
    ts = np.arange(0, 40_001, 100)
    mid = np.where(ts > 30_000, 200.0, 100.0)
    r = L.label_segment(np.array([25_000]), np.array([0.1]), ts, mid, 0, 30_000, 5_000, cfg())
    assert r["label"][0] == L.NEUTRAL and r["future_max"][0] == 100.0


def test_realized_volatility_threshold_matches_formula_and_ignores_the_future():
    a = 0.0004
    ts = np.arange(0, 40_001, 1_000)
    mid = 100.0 * np.exp(a * (np.arange(len(ts)) % 2))
    c = cfg(min_move_bps=0.1, up_multiplier=2.0, down_multiplier=0.5)
    r = L.label_segment(np.array([20_000]), np.array([0.1]), ts, mid, 0, 40_000, 5_000, c)
    sigma = a * 1e4 * math.sqrt(5)
    assert r["sigma_bps"][0] == pytest.approx(sigma)
    assert r["up_barrier_bps"][0] == pytest.approx(2 * sigma)
    assert r["down_barrier_bps"][0] == pytest.approx(0.5 * sigma)
    shocked = np.where(ts > 20_000, mid * 3, mid)
    r2 = L.label_segment(np.array([20_000]), np.array([0.1]), ts, shocked, 0, 40_000, 5_000, c)
    assert r2["sigma_bps"][0] == r["sigma_bps"][0]


def test_atr_volatility():
    ts = np.arange(0, 20_001, 1_000)
    mid = np.where((ts // 1_000) % 5 == 2, 100.1, 100.0)
    v = L.volatility_bps(ts, mid, 20_000, 5_000, 0, cfg(vol_method="atr"))
    assert v == pytest.approx(10.0)


def test_cost_floor_and_missing_history():
    c = cfg(cost_multiple=2.0, round_trip_fee_bps=10.0)
    r = run([(1_000, 100.2)], c, spread=1.0)
    assert r["up_barrier_bps"] == pytest.approx(22.0) and r["label"] == L.NEUTRAL
    early = L.label_segment(np.array([5_000]), np.array([0.1]), np.arange(0, 30_001, 100),
                            np.full(301, 100.0), 0, 30_000, 5_000, cfg())
    assert early["status"][0] == L.NO_VOL


def test_config_validation():
    with pytest.raises(ConfigError):
        LabelConfig(primary_horizon_ms=2_000)
    with pytest.raises(ConfigError):
        LabelConfig(ambiguity_policy="guess")
