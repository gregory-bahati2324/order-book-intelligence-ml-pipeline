"""Regression coverage for directional labels from completed false-breakout candidates."""

from __future__ import annotations

import numpy as np

from app.ml import labels_impulse as LI
from app.ml import impulse_view as IV
from app.ml.labels import DOWN, NEUTRAL, UP
from app.ml.config import ImpulseLabelConfig

BASE = 2_000.0
T0 = 1_700_000_000_000


def cfg(**kw):
    values = dict(
        vol_lookback_ms=2_000, vol_sample_ms=500, vol_horizon_ms=1_000,
        onset_multiplier=0.0, onset_min_bps=1.0,
        sharp_multiplier=0.0, sharp_min_bps=3.0, sharp_window_ms=1_000,
        significant_multiplier=0.0, significant_min_bps=3.0, continuation_window_ms=5_000,
        impulse_pullback_fraction=0.0, pullback_fraction=0.1,
        strong_multiplier=0.0, strong_min_bps=10.0,
        max_duration_ms=20_000, reversal_fraction=0.5,
        neutral_horizon_ms=2_000, neutral_cooldown_ms=1_000, neutral_spacing_ms=2_000,
    )
    return ImpulseLabelConfig(**{**values, **kw})


def label(waypoints, tail_ms=8_000, c=None):
    points = [(0, 0.0), *[(5_000 + t, b) for t, b in waypoints]]
    points.append((points[-1][0] + tail_ms, points[-1][1]))
    t = np.arange(0, points[-1][0] + 1, 100)
    bps = np.interp(t, [x for x, _ in points], [y for _, y in points])
    ts = T0 + t
    mid = BASE * (1 + bps / 1e4)
    c = c or cfg()
    events, samples = LI.label_segment(ts, np.zeros(len(ts)), ts, mid, int(ts[0]), int(ts[-1]), c)
    return events, samples, c


def test_completed_false_breakouts_keep_their_outcome_and_label_by_direction():
    for waypoints, expected in (
        ([(0, 0), (500, 4), (9_000, 4)], UP),
        ([(0, 0), (500, -4), (9_000, -4)], DOWN),
    ):
        events, samples, _ = label(waypoints)
        assert len(events) == 1
        event = events[0]
        assert event.outcome == LI.FALSE_BREAKOUT
        directional = [s for s in samples if s.label != NEUTRAL]
        assert len(directional) == 1
        assert directional[0].label == expected
        assert directional[0].event == 0
        assert event.outcome == LI.FALSE_BREAKOUT  # training selection never rewrites diagnostics



def test_confirmed_up_and_down_movements_remain_directional():
    for waypoints, expected in (
        ([(0, 0), (500, 4), (2_500, 8), (5_000, 8)], UP),
        ([(0, 0), (500, -4), (2_500, -8), (5_000, -8)], DOWN),
    ):
        events, samples, _ = label(waypoints)
        movement = next(e for e in events if e.outcome == LI.MOVEMENT)
        assert movement.label == expected
        assert any(s.event >= 0 and s.event < len(events) and s.label == expected
                   for s in samples)


def test_incomplete_candidates_do_not_become_directional_samples():
    events, samples, _ = label([(0, 0), (500, 4)], tail_ms=600)
    assert [e.outcome for e in events] == [LI.INCOMPLETE]
    assert not [s for s in samples if s.label in (UP, DOWN)]


def test_one_false_breakout_generates_only_configured_sample_count():
    c = cfg(event_samples=3, event_sample_spacing_ms=300)
    events, samples, _ = label([(0, 0), (500, 4), (9_000, 4)], c=c)
    selected = [s for s in samples if s.event == 0]
    assert len(selected) == c.event_samples
    assert len({s.ts for s in selected}) == len(selected)
    assert all(s.label == UP for s in selected)
    assert events[0].outcome == LI.FALSE_BREAKOUT


def test_explorer_keeps_false_breakout_filter_and_includes_it_in_directional_navigation():
    base = dict(movement_start_ts=1_000, direction=1, outcome=LI.FALSE_BREAKOUT,
                strength=LI.NO_STRENGTH, end_ts=2_000)
    ev = [base]
    empty = np.array([], dtype=np.int64)
    assert IV.find("UP", "next", 0, ev, empty, empty)["ts_ms"] == 1_000
    assert IV.find("FALSE_BREAKOUT", "next", 0, ev, empty, empty)["ts_ms"] == 1_000
    assert IV.find("DOWN", "next", 0, ev, empty, empty)["ts_ms"] is None
