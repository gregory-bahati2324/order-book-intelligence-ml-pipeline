"""Explorer queries over impulse-onset labels, and comparing parameter sets (pure NumPy)."""

from __future__ import annotations

import json

import numpy as np

from app.ml import impulse_view as IV
from app.ml import labels as L
from app.ml import labels_impulse as LI
from app.ml.config import ImpulseLabelConfig, impulse_config_from

T0 = 1_700_000_000_000
BASE = 2_000.0


def market(n=9_000, seed=4):
    rng = np.random.default_rng(seed)
    regime = np.repeat(np.exp(rng.normal(0, 0.6, n // 300 + 1)), 300)[:n]
    ts = T0 + 100 * np.arange(n)
    return ts, BASE * np.exp(np.cumsum(rng.normal(0, 0.25e-4, n) * regime))


CFG = dict(vol_lookback_ms=5_000, vol_sample_ms=500, vol_horizon_ms=1_000, sharp_min_bps=2.0,
           significant_multiplier=0.5, significant_min_bps=1.0, strong_multiplier=1.5,
           strong_min_bps=3.0, impulse_pullback_fraction=0.2, pullback_fraction=0.2,
           onset_min_bps=1.0, neutral_horizon_ms=2_000, neutral_cooldown_ms=1_000,
           neutral_spacing_ms=1_000)


def run_preview(overrides=None, lo_off=60_000, span=800_000):
    ts, mid = market()
    cfg = impulse_config_from({**CFG, **(overrides or {})})
    segs = {0: {"start_ms": int(ts[0]), "ready_ms": int(ts[0]), "valid_end_ms": int(ts[-1])}}
    lo = int(ts[0]) + lo_off
    return IV.preview({0: (ts, mid)}, segs, cfg, lo, lo + span, 100, 10_000), lo, cfg


def test_preview_returns_events_samples_and_a_summary_without_storing_anything():
    out, lo, cfg = run_preview()
    assert out["events"] and out["samples"]
    s = out["summary"]
    assert s["UP"] + s["DOWN"] == s["small"] + s["strong"] + s["false_breakout"] > 10
    assert s["samples_UP"] + s["samples_DOWN"] > 0 and s["samples_NEUTRAL"] > 0
    assert all(lo <= e["movement_start_ts"] < lo + 800_000 for e in out["events"])
    json.dumps(out)  # JSON-ready as it is
    for e in out["events"]:
        assert e["movement_start_ts"] <= e["onset_ts"] <= e["sharp_ts"] <= e["confirmation_ts"]
        assert e["peak_ts"] <= e["end_ts"]
        if e["outcome"] == LI.MOVEMENT:
            assert e["confirmation_ts"] <= e["peak_ts"]


def test_two_configurations_can_be_compared_on_the_same_window():
    a, _, _ = run_preview()
    stricter, _, _ = run_preview({"sharp_multiplier": 2.5, "sharp_min_bps": 3.0,
                                  "significant_multiplier": 4.0, "significant_min_bps": 7.0,
                                  "strong_multiplier": 6.0, "strong_min_bps": 12.0})
    looser, _, _ = run_preview({"sharp_multiplier": 1.0, "sharp_min_bps": 1.5,
                                "significant_multiplier": 0.5, "significant_min_bps": 0.5,
                                "strong_multiplier": 3.0, "strong_min_bps": 6.0})
    # Directional navigation includes false breakouts; compare confirmed movements here.
    n = lambda r: r["summary"]["small"] + r["summary"]["strong"]  # noqa: E731
    assert n(stricter) < n(a) < n(looser)
    # a smaller pullback allowance and a shorter continuation window accept fewer movements
    tight, _, _ = run_preview({"pullback_fraction": 0.05, "continuation_window_ms": 2_000})
    loose, _, _ = run_preview({"pullback_fraction": 0.6, "continuation_window_ms": 12_000})
    assert n(tight) < n(loose)
    # sparser neutral selection gives fewer neutral decisions
    sparse, _, _ = run_preview({"neutral_spacing_ms": 20_000})
    assert sparse["summary"]["samples_NEUTRAL"] < a["summary"]["samples_NEUTRAL"]


def test_preview_decisions_precede_movement_start_and_stay_on_the_grid():
    out, _, cfg = run_preview({"event_samples": 2})
    by_id = {e["event_id"]: e for e in out["events"]}
    for s in out["samples"]:
        assert s["ts_ms"] % 100 == 0
        if s["role"] == "event":
            assert s["lead_ms"] >= cfg.onset_lead_ms
            assert s["lead_ms"] == by_id[s["event_id"]]["movement_start_ts"] - s["ts_ms"] if s["event_id"] in by_id else True


def test_bucket_counts_add_up_and_have_the_legacy_shape():
    ts = np.array([0, 100, 150, 900, 1_000, 2_500], np.int64) + T0
    label = np.array([L.UP, L.NEUTRAL, L.UP, L.DOWN, L.UP, L.NEUTRAL], np.int8)
    c = IV.bucket_counts(ts, label, T0, T0 + 3_000, 1_000)
    assert c == {"UP": [2, 1, 0], "NEUTRAL": [1, 0, 1], "DOWN": [1, 0, 0], "UNLABELLED": [0, 0, 0]}
    assert sum(sum(v) for k, v in c.items() if k != "UNLABELLED") == len(ts)


def _events():
    base = dict(event_id=0, segment_id=0, label_name="UP", onset_ts=0, confirmation_ts=0,
                peak_ts=0, end_ts=0, origin_price=1.0, onset_price=1.0, sharp_price=1.0, confirm_price=1.0,
                peak_price=1.0, sigma_bps=1.0, onset_bps=1.0, sharp_bps=1.5, confirm_bps=2.0, strong_bps=5.0,
                peak_bps=3.0, duration_ms=1_000, time_to_confirm_ms=500)
    spec = [(1_000, 1, LI.MOVEMENT, LI.SMALL), (2_000, -1, LI.MOVEMENT, LI.STRONG),
            (3_000, 1, LI.FALSE_BREAKOUT, -1), (4_000, 1, LI.MOVEMENT, LI.STRONG),
            (5_000, -1, LI.OVERLAP_SUPPRESSED, -1)]
    return [{**base, "movement_start_ts": t, "end_ts": t + 500, "direction": d, "outcome": o,
             "strength": s, "event_id": i} for i, (t, d, o, s) in enumerate(spec)]


def test_find_steps_through_events_of_each_kind_both_ways():
    ev = _events()
    sts, sl = np.array([100, 200, 300], np.int64), np.array([1, 2, 1], np.int8)
    f = lambda kind, ts, d="next": IV.find(kind, d, ts, ev, sts, sl)  # noqa: E731
    assert f("UP", 0)["ts_ms"] == 1_000 and f("UP", 1_000)["ts_ms"] == 3_000
    assert f("UP", 4_000)["ts_ms"] is None and f("UP", 4_000, "prev")["ts_ms"] == 3_000
    assert f("DOWN", 0)["ts_ms"] == 2_000 and f("DOWN", 0)["episodes"] == 1  # suppressed excluded
    assert f("STRONG", 0)["episodes"] == 2 and f("SMALL", 0)["ts_ms"] == 1_000
    assert f("FALSE_BREAKOUT", 0)["ts_ms"] == 3_000 and f("OVERLAP", 0)["ts_ms"] == 5_000
    assert f("NEUTRAL", 0)["ts_ms"] == 100 and f("NEUTRAL", 100)["ts_ms"] == 300
    assert f("UP", 4_000)["position"] is None and f("UP", 1_000)["position"] == 2
    try:
        f("MEDIUM", 0)
        raise AssertionError("an extra class must be refused")
    except ValueError:
        pass


def test_summary_counts_are_consistent_with_events_and_samples():
    ev = _events()
    s = IV.summarize(ev, [(L.UP, 0), (L.DOWN, 1), (L.NEUTRAL, -1), (L.NEUTRAL, -1)])
    assert (s["UP"], s["DOWN"], s["small"], s["strong"]) == (3, 1, 1, 2)
    assert (s["false_breakout"], s["overlap_suppressed"], s["incomplete"]) == (1, 1, 0)
    assert (s["samples_UP"], s["samples_DOWN"], s["samples_NEUTRAL"]) == (1, 1, 2)
    assert IV.nearest_event(ev, 2_900)["event_id"] == 2 and IV.nearest_event([], 5) is None
    assert set(IV.KINDS) == {"UP", "DOWN", "NEUTRAL", "STRONG", "SMALL", "FALSE_BREAKOUT", "OVERLAP"}
