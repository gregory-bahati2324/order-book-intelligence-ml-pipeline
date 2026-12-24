"""Impulse onset labels: a sharp move that then continues. Detection, strength, pullback and
time limits, false breakouts, overlaps, sample selection and leakage. Pure NumPy."""

from __future__ import annotations

import numpy as np
import pytest

from app.ml import labels_impulse as LI
from app.ml.config import ConfigError, ImpulseLabelConfig, impulse_config_from
from app.ml.labels import DOWN, NEUTRAL, UP

BASE = 2_000.0
T0 = 1_700_000_000_000


def cfg(**kw) -> ImpulseLabelConfig:
    """Fixed bps distances (multipliers 0) so results do not depend on measured volatility:
    onset 1, sharp 3 within 1 s, additional continuation 3 within 5 s after the sharp peak,
    no impulse pullback, continuation pullback 10% of the sharp distance, strong 10."""
    base = dict(
        vol_lookback_ms=2_000, vol_sample_ms=500, vol_horizon_ms=1_000,
        onset_multiplier=0.0, onset_min_bps=1.0,
        sharp_multiplier=0.0, sharp_min_bps=3.0, sharp_window_ms=1_000,
        significant_multiplier=0.0, significant_min_bps=3.0, continuation_window_ms=5_000,
        impulse_pullback_fraction=0.0, pullback_fraction=0.1,
        strong_multiplier=0.0, strong_min_bps=10.0,
        max_duration_ms=20_000, reversal_fraction=0.5,
        neutral_horizon_ms=2_000, neutral_cooldown_ms=1_000, neutral_spacing_ms=2_000,
    )
    return ImpulseLabelConfig(**{**base, **kw})


def path(waypoints, quiet_ms=5_000, tail_ms=8_000, step=100):
    """Piecewise-linear price in bps from BASE. ``waypoints`` = [(ms after the quiet start, bps)].
    A flat quiet stretch comes first (volatility history) and a flat tail follows."""
    pts = [(0, 0.0), *[(quiet_ms + t, b) for t, b in waypoints]]
    pts.append((pts[-1][0] + tail_ms, pts[-1][1]))
    t = np.arange(0, pts[-1][0] + 1, step)
    bps = np.interp(t, [p[0] for p in pts], [p[1] for p in pts])
    return T0 + t, BASE * (1 + bps / 1e4)


def run(waypoints, c=None, tail_ms=8_000, **kw):
    c = c or cfg(**kw)
    ts, mid = path(waypoints, tail_ms=tail_ms)
    events, samples = LI.label_segment(ts, np.zeros(len(ts)), ts, mid, int(ts[0]), int(ts[-1]), c)
    return events, samples, ts, c


def moves(events):
    return [e for e in events if e.outcome == LI.MOVEMENT]


# sharp 4 bps in 0.5 s, then on to 8 bps over 2 s, then flat
UP_MOVE = [(0, 0), (500, 4), (2_500, 8), (5_000, 8)]


# ------------------------------------------------------------------ the three classes


def test_up_is_a_sharp_move_that_then_continues_to_a_significant_distance():
    events, samples, ts, c = run(UP_MOVE)
    (e,) = moves(events)
    assert e.label == UP and e.strength == LI.SMALL
    assert e.movement_start_ts == e.origin_ts == T0 + 5_000  # rolling local reference
    assert e.onset_ts == T0 + 5_200  # first update at or beyond 1 bps
    assert e.sharp_ts == T0 + 5_400  # 3 bps, 0.4 s after the start: within the 1 s window
    assert e.confirmation_ts == T0 + 6_600  # 6 bps: the continuation
    assert e.movement_start_ts < e.onset_ts <= e.sharp_ts < e.confirmation_ts <= e.peak_ts
    assert (e.onset_bps, e.sharp_bps) == (1.0, 3.0)
    assert e.confirm_bps >= e.sharp_bps + c.significant_min_bps
    assert 7.9 < e.peak_bps < 8.1
    # the decision ends before the move starts
    up = [s for s in samples if s.label == UP]
    assert len(up) == 1 and up[0].ts < e.movement_start_ts


def test_down_is_the_mirror_image():
    events, _, _, _ = run([(w, -b) for w, b in UP_MOVE])
    (e,) = moves(events)
    assert e.label == DOWN and e.direction == -1
    assert e.movement_start_ts == T0 + 5_000 and e.sharp_ts == T0 + 5_400
    assert e.origin_price > e.peak_price and 7.9 < e.peak_bps < 8.1


def test_quiet_market_has_no_event_and_only_spaced_neutral_samples():
    rng = np.random.default_rng(1)
    ts = T0 + 100 * np.arange(3_000)
    mid = BASE * (1 + rng.uniform(-0.4, 0.4, len(ts)) / 1e4)  # always inside the onset distance
    c = cfg()
    events, samples = LI.label_segment(ts, np.zeros(len(ts)), ts, mid, int(ts[0]), int(ts[-1]), c)
    assert events == []
    assert samples and {s.label for s in samples} == {NEUTRAL}
    assert np.diff([s.ts for s in samples]).min() >= c.neutral_spacing_ms
    assert len(samples) <= len(ts) * 100 / c.neutral_spacing_ms + 1  # not one per 100 ms


# ------------------------------------------------------------------ sharp first


def test_a_slow_drift_is_not_sharp_even_if_it_goes_far():
    events, _, _, _ = run([(0, 0), (12_000, 8)])  # 8 bps in 12 s: only 0.67 bps per second
    assert events == []


def test_the_sharp_move_must_be_fast_enough_for_the_sharp_window():
    slow_start = [(0, 0), (1_500, 4), (3_000, 8), (5_000, 8)]  # 4 bps takes 1.5 s
    assert moves(run(slow_start, sharp_window_ms=1_000)[0]) == []
    (e,) = moves(run(slow_start, sharp_window_ms=2_000)[0])
    assert e.label == UP and e.sharp_ts - e.movement_start_ts <= 2_000


def test_sharp_up_that_fails_then_a_real_fall_past_the_start_is_a_down_movement():
    # a sharp rise that is undone, then a fall that carries on well below where it began
    events, samples, _, _ = run([(0, 0), (400, 4), (900, -2), (2_500, -9), (5_000, -9)])
    assert [(e.label, e.outcome) for e in events] == [(UP, LI.FALSE_BREAKOUT), (DOWN, LI.MOVEMENT)]
    assert UP in {s.label for s in samples}  # rejected upward candidate is now a training label
    assert DOWN in {s.label for s in samples}


def test_a_failed_breakout_giving_its_move_back_is_not_a_down_movement():
    # up 5 bps (short of 6), then back to just under where it started: a fall big enough to
    # qualify by itself, but it only undoes the breakout, so it is suppressed, not labelled
    events, samples, _, _ = run([(0, 0), (300, 5), (1_000, -1.5), (6_000, -1.5)])
    # The downward snap-back happens inside the strict impulse phase and is rejected as
    # an impulse, rather than being promoted to a separate DOWN movement.
    assert all(e.outcome != LI.MOVEMENT for e in events)
    assert UP in {s.label for s in samples}  # completed rejected upward candidate
    assert DOWN in {s.label for s in samples}  # completed rejected snap-back candidate


# ------------------------------------------------------------------ impulse cleanliness and trend independence


def test_a_pullback_during_the_sharp_impulse_invalidates_the_candidate():
    # Price advances, retraces before the sharp threshold is completed, then recovers.
    # The later recovery must not hide the pullback inside the impulse phase.
    wp = [(0, 0), (300, 2.0), (500, 1.8), (1_000, 4.0), (2_500, 8.0), (4_000, 8.0)]
    events, samples, _, _ = run(wp)
    assert not moves(events)
    assert UP in {s.label for s in samples}
    assert all(e.outcome == LI.FALSE_BREAKOUT for e in events)


def test_configured_tiny_impulse_pullback_can_be_tolerated():
    # A 0.05 bps retracement is rejected at the strict default (0), but can be allowed
    # explicitly as 5% of the 3 bps sharp threshold.
    wp = [(0, 0), (200, 2.0), (400, 1.95), (600, 4.0), (2_500, 8.0), (5_000, 8.0)]
    assert not moves(run(wp)[0])
    assert len(moves(run(wp, impulse_pullback_fraction=0.05)[0])) == 1


def test_impulses_are_detected_inside_an_existing_uptrend_not_only_at_reversals():
    # The market is already rising before the sharp acceleration begins. No trend reversal
    # or fresh market bottom is required for the later UP impulse to qualify.
    wp = [(0, 0), (4_000, 4), (4_500, 8), (6_500, 12), (9_000, 12)]
    events, _, _, _ = run(wp)
    assert any(e.outcome == LI.MOVEMENT and e.label == UP for e in events)


def test_impulses_are_detected_inside_an_existing_downtrend_not_only_at_reversals():
    wp = [(0, 0), (4_000, -4), (4_500, -8), (6_500, -12), (9_000, -12)]
    events, _, _, _ = run(wp)
    assert any(e.outcome == LI.MOVEMENT and e.label == DOWN for e in events)


# ------------------------------------------------------------------ continuation


def test_a_sharp_move_that_stops_short_is_a_false_breakout_directional_label():
    events, samples, ts, c = run([(0, 0), (500, 4), (9_000, 4)], tail_ms=8_000)  # stalls at 4
    assert [e.outcome for e in events] == [LI.FALSE_BREAKOUT]
    fb = events[0]
    assert fb.strength == LI.NO_STRENGTH and fb.end_ts == fb.sharp_ts + c.continuation_window_ms
    directional = [s for s in samples if s.label != NEUTRAL]
    assert directional and {s.label for s in directional} == {UP}
    assert all(fb.outcome == LI.FALSE_BREAKOUT and s.event == 0 for s in directional)
    lo, hi = fb.movement_start_ts - c.neutral_horizon_ms, fb.end_ts + c.neutral_cooldown_ms
    assert not [s for s in samples if s.label == NEUTRAL and lo <= s.ts <= hi]
    assert all(s.label == UP and s.event == 0 for s in directional)


def test_a_sharp_move_that_fades_is_a_false_breakout():
    events, _, _, _ = run([(0, 0), (500, 4), (1_500, 2), (4_000, 2)])  # gives back 2 of 4 bps
    assert [e.outcome for e in events][:1] == [LI.FALSE_BREAKOUT]
    assert moves(events) == []


def test_the_continuation_time_limit_is_adjustable():
    slow_after = [(0, 0), (500, 4), (7_500, 8), (9_000, 8)]  # 4 -> 6 bps takes ~3.5 s more
    assert len(moves(run(slow_after, continuation_window_ms=5_000)[0])) == 1
    assert moves(run(slow_after, continuation_window_ms=2_000)[0]) == []


def test_a_large_move_during_the_impulse_does_not_replace_post_impulse_continuation():
    # The impulse itself already exceeds the old total-distance target, but price never
    # extends farther after the sharp phase. It must not be labelled as a movement.
    t = np.arange(0, 20_001, 100)
    bps = np.where(t >= 5_500, 8.0, 0.0)  # one abrupt jump, then a completely flat path
    ts = T0 + t
    mid = BASE * (1 + bps / 1e4)
    events, samples = LI.label_segment(ts, np.zeros(len(ts)), ts, mid, int(ts[0]), int(ts[-1]), cfg())
    assert events and all(e.outcome != LI.MOVEMENT for e in events)
    assert UP in {s.label for s in samples}  # completed false breakout, not a confirmed movement


# ------------------------------------------------------------------ the pullback


def test_a_small_pullback_on_the_way_is_allowed_a_large_one_is_not():
    # Sharp impulse reaches 4 bps, then continuation extends beyond the impulse peak.
    # The allowed continuation give-back is 10% of 3 bps = 0.3 bps.
    ok = [(0, 0), (500, 4), (900, 3.8), (3_000, 8), (5_000, 8)]
    bad = [(0, 0), (500, 4), (900, 3.6), (3_000, 8), (5_000, 8)]
    assert [e.outcome for e in run(ok)[0]][:1] == [LI.MOVEMENT]
    assert moves(run(bad)[0]) == []
    assert LI.FALSE_BREAKOUT in {e.outcome for e in run(bad)[0]}
    assert len(moves(run(bad, pullback_fraction=0.2)[0])) == 1


# ------------------------------------------------------------------ small vs strong


def test_small_and_strong_movements_keep_the_same_class():
    small, _, _, _ = run(UP_MOVE)
    strong, _, _, _ = run([(0, 0), (500, 5), (3_000, 14), (6_000, 14)])
    (a,), (b,) = moves(small), moves(strong)
    assert a.label == b.label == UP
    assert (a.strength, b.strength) == (LI.SMALL, LI.STRONG)
    assert a.peak_bps < 10 <= b.peak_bps
    assert LI.STRENGTH_NAMES == {0: "small", 1: "strong"}  # metadata, not extra classes


# ------------------------------------------------------------------ reversals and overlaps


def test_reversal_gives_an_up_and_then_a_down_movement():
    events, _, _, _ = run([(0, 0), (500, 8), (2_000, 8.5), (2_500, -1), (4_500, -8), (6_000, -8)])
    up, down = moves(events)
    assert (up.label, down.label) == (UP, DOWN)
    assert down.movement_start_ts >= up.peak_ts  # a reversal starts where the other peaked


def test_overlapping_opposite_movement_is_suppressed_not_double_counted():
    # an upward movement that survives a deep pullback (reversal_fraction 0.9); the pullback
    # is itself a confirmed fall that overlaps it. The movement confirmed first is kept.
    wp = [(0, 0), (400, 8), (800, 1.5), (1_200, 10), (3_000, 10)]
    events, samples, _, _ = run(wp, reversal_fraction=0.9)
    kept, dropped = moves(events), [e for e in events if e.outcome == LI.OVERLAP_SUPPRESSED]
    assert [e.label for e in kept] == [UP] and [e.label for e in dropped] == [DOWN]
    assert kept[0].confirmation_ts < dropped[0].confirmation_ts
    assert dropped[0].movement_start_ts < kept[0].peak_ts
    assert dropped[0].strength == LI.NO_STRENGTH
    assert DOWN not in {s.label for s in samples}


def test_same_path_with_default_reversal_splits_into_separate_movements():
    wp = [(0, 0), (400, 8), (800, 1.5), (1_200, 10), (3_000, 10)]
    events, _, _, _ = run(wp)
    assert [e.outcome for e in events] == [LI.MOVEMENT] * 3
    assert [e.label for e in events] == [UP, DOWN, UP]


def test_kept_movements_never_overlap():
    rng = np.random.default_rng(5)
    for _ in range(20):
        steps = rng.normal(0, 2.5, 150).cumsum()
        ts = T0 + 100 * np.arange(len(steps) + 60)
        mid = BASE * (1 + np.concatenate([np.zeros(60), steps]) / 1e4)
        ev, _ = LI.label_segment(ts, np.zeros(len(ts)), ts, mid, int(ts[0]), int(ts[-1]), cfg())
        kept = sorted(moves(ev), key=lambda e: e.movement_start_ts)
        for a, b in zip(kept, kept[1:], strict=False):
            assert b.movement_start_ts >= a.peak_ts


def test_data_ending_before_the_continuation_can_be_judged_is_incomplete():
    ts, mid = path([(0, 0), (500, 4)], tail_ms=600)  # sharp at +400 ms; data ends at +1100 ms
    events, samples = LI.label_segment(ts, np.zeros(len(ts)), ts, mid, int(ts[0]), int(ts[-1]), cfg())
    assert [e.outcome for e in events] == [LI.INCOMPLETE]
    assert UP not in {s.label for s in samples} and DOWN not in {s.label for s in samples}


# ------------------------------------------------------------------ samples and leakage


def test_event_decisions_end_strictly_before_movement_start():
    for seed in range(15):
        rng = np.random.default_rng(seed)
        bps = np.concatenate([np.zeros(60), rng.normal(0, 2.0, 400).cumsum()])
        ts = T0 + 100 * np.arange(len(bps))
        mid = BASE * (1 + bps / 1e4)
        c = cfg(event_samples=3, event_sample_spacing_ms=300, onset_lead_ms=100)
        ev, samples = LI.label_segment(ts, np.zeros(len(ts)), ts, mid, int(ts[0]), int(ts[-1]), c)
        for s in samples:
            if s.label != NEUTRAL:
                e = ev[s.event]
                assert e.outcome in (LI.MOVEMENT, LI.FALSE_BREAKOUT) and e.label == s.label
                assert s.ts <= e.movement_start_ts - c.onset_lead_ms  # strictly earlier
                assert s.ts < e.onset_ts <= e.sharp_ts <= e.confirmation_ts
                if e.outcome == LI.MOVEMENT:
                    assert e.sharp_ts < e.confirmation_ts
                else:
                    assert e.confirmation_ts == e.sharp_ts


def test_neutral_samples_have_no_movement_start_in_their_future():
    rng = np.random.default_rng(3)
    bps = np.concatenate([np.zeros(60), rng.normal(0, 1.6, 1_500).cumsum() * 0.6])
    ts = T0 + 100 * np.arange(len(bps))
    mid = BASE * (1 + bps / 1e4)
    c = cfg()
    ev, samples = LI.label_segment(ts, np.zeros(len(ts)), ts, mid, int(ts[0]), int(ts[-1]), c)
    starts = np.array([e.movement_start_ts for e in ev])
    neutral = [s for s in samples if s.label == NEUTRAL]
    assert neutral and len(ev) > 0
    for s in neutral:
        assert not np.any((starts > s.ts) & (starts <= s.ts + c.neutral_horizon_ms))
        for e in ev:  # and not inside a movement or its cooldown
            assert not (e.movement_start_ts <= s.ts <= e.end_ts + c.neutral_cooldown_ms)


def test_the_label_of_a_movement_is_fixed_by_data_up_to_its_confirmation():
    """Future prices only confirm: cut the path at the confirmation and the movement, its
    start, sharp move and confirmation are unchanged (only follow-through metadata may differ)."""
    ts, mid = path([(0, 0), (500, 5), (3_000, 14), (4_000, 14), (6_000, 0)])
    c = cfg()
    full, _ = LI.label_segment(ts, np.zeros(len(ts)), ts, mid, int(ts[0]), int(ts[-1]), c)
    (e,) = moves(full)[:1]
    cut = ts <= e.confirmation_ts
    part, _ = LI.label_segment(ts[cut], np.zeros(cut.sum()), ts[cut], mid[cut], int(ts[0]),
                               int(ts[cut][-1]), c)
    (p,) = moves(part)[:1]
    assert (p.movement_start_ts, p.onset_ts, p.sharp_ts, p.confirmation_ts, p.label) == (
        e.movement_start_ts, e.onset_ts, e.sharp_ts, e.confirmation_ts, e.label)


def test_event_times_are_always_in_order_whatever_the_path():
    """origin <= onset <= sharp <= confirmation <= peak <= end, for every outcome."""
    for seed in range(25):
        rng = np.random.default_rng(100 + seed)
        regime = np.repeat(np.exp(rng.normal(0, 0.7, 20)), 100)
        bps = np.concatenate([np.zeros(60), (rng.normal(0, 1.2, 1_940) * regime[:1_940]).cumsum()])
        ts = T0 + 100 * np.arange(len(bps))
        mid = BASE * (1 + bps / 1e4)
        ev, _ = LI.label_segment(ts, np.zeros(len(ts)), ts, mid, int(ts[0]), int(ts[-1]), cfg())
        assert ev
        for e in ev:
            assert e.origin_ts <= e.onset_ts <= e.sharp_ts <= e.confirmation_ts
            assert e.peak_ts <= e.end_ts
            assert e.sharp_ts - e.origin_ts <= cfg().sharp_window_ms  # the sharp move was fast
            if e.outcome == LI.MOVEMENT:
                assert e.confirmation_ts <= e.peak_ts
                assert e.confirmation_ts > e.sharp_ts
                assert e.confirmation_ts - e.sharp_ts <= cfg().continuation_window_ms
                assert e.peak_bps >= e.confirm_bps - 1e-9


# ------------------------------------------------------------------ parameters


def test_distances_change_the_result_without_touching_source():
    assert len(moves(run(UP_MOVE, significant_min_bps=3.0)[0])) == 1
    assert moves(run(UP_MOVE, significant_min_bps=5.0, strong_min_bps=12.0)[0]) == []
    assert len(moves(run(UP_MOVE, sharp_min_bps=3.0)[0])) == 1
    assert moves(run(UP_MOVE, sharp_min_bps=5.5, significant_min_bps=6.0)[0]) == []  # 5.5 takes > 1 s
    quiet_ts = T0 + 100 * np.arange(3_000)
    quiet = BASE * (1 + np.random.default_rng(1).uniform(-0.4, 0.4, 3_000) / 1e4)

    def count(spacing):
        c = cfg(neutral_spacing_ms=spacing)
        return len(LI.label_segment(quiet_ts, np.zeros(3_000), quiet_ts, quiet, T0, int(quiet_ts[-1]), c)[1])

    assert count(1_000) > 3 * count(4_000) > 0  # denser or sparser neutral sampling


def test_volatility_adjustment_raises_the_distances_in_a_noisy_market():
    for amp, expect_larger in ((0.2, False), (3.0, True)):
        rng = np.random.default_rng(2)
        bps = np.concatenate([np.zeros(120), rng.normal(0, amp, 80)])
        ts = T0 + 100 * np.arange(len(bps))
        mid = BASE * (1 + bps / 1e4)
        c = cfg(vol_lookback_ms=5_000, vol_sample_ms=500, vol_horizon_ms=1_000,
                onset_multiplier=1.0, sharp_multiplier=2.0, significant_multiplier=4.0,
                strong_multiplier=6.0)
        sigma = LI.volatility_bps(ts, mid, int(ts[150]), 1_000, int(ts[0]), c)
        onset, sharp, significant, strong = LI.thresholds(c, sigma, 0.0)
        assert (sharp > c.sharp_min_bps) == expect_larger
        assert onset <= sharp <= significant <= strong


def test_cost_floor_raises_the_significant_distance():
    c = cfg(cost_multiple=1.0, round_trip_fee_bps=6.0)
    assert LI.thresholds(c, 0.0, 2.0) == (1.0, 3.0, 8.0, 11.0)
    assert LI.thresholds(cfg(), 0.0, 2.0) == (1.0, 3.0, 3.0, 10.0)


def test_config_rejects_inconsistent_values_and_overrides_are_typed():
    for bad in (["sharp_min_bps=0.2"], ["strong_min_bps=3"],
                ["max_duration_ms=5000"], ["pullback_fraction=1.5"],
                ["impulse_pullback_fraction=1.5"], ["reversal_fraction=0"],
                ["sharp_window_ms=0"], ["onset_lead_ms=0"], ["nonsense=1"], ["onset_min_bps"],
                ["confirm_min_bps=4"]):  # a parameter of the previous version no longer exists
        with pytest.raises(ConfigError):
            impulse_config_from({}, bad)
    c = impulse_config_from({"onset_multiplier": 0.3}, ["sharp_window_ms=800", "vol_method=atr"])
    assert (c.onset_multiplier, c.sharp_window_ms, c.vol_method) == (0.3, 800, "atr")
    assert c.horizons_ms == (c.sharp_window_ms + c.continuation_window_ms,)
    assert c.reach_ms >= c.max_duration_ms


# ------------------------------------------------------------------ where a movement "starts"


def test_start_reference_decides_whether_the_onset_threshold_sets_the_start():
    (o,) = moves(run(UP_MOVE)[0])  # default: the rolling local reference
    (n,) = moves(run(UP_MOVE, start_reference="onset")[0])
    assert o.movement_start_ts == o.origin_ts == T0 + 5_000
    assert n.origin_ts == o.origin_ts and n.movement_start_ts == n.onset_ts == T0 + 5_200
    assert n.sharp_ts == o.sharp_ts and n.confirmation_ts == o.confirmation_ts
    (late,) = moves(run(UP_MOVE, start_reference="onset", onset_min_bps=2.0)[0])
    (same,) = moves(run(UP_MOVE, onset_min_bps=2.0)[0])
    assert late.movement_start_ts > n.movement_start_ts and same.movement_start_ts == o.movement_start_ts
    _, samples, _, _ = run(UP_MOVE, start_reference="onset")
    assert all(s.ts < n.movement_start_ts for s in samples if s.label != NEUTRAL)
    with pytest.raises(ConfigError):
        impulse_config_from({}, ["start_reference=middle"])


# ------------------------------------------------------------------ documentation stays complete


def test_every_parameter_is_documented_and_known_to_the_explorer():
    import dataclasses
    import json
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    docs = (root / "backend" / "docs" / "ml" / "IMPULSE_ONSET_LABELS.md").read_text(encoding="utf-8")
    fields = [f.name for f in dataclasses.fields(ImpulseLabelConfig)]
    assert [n for n in fields if f"`{n}`" not in docs] == [], "undocumented parameter"
    ui = root / "frontend" / "src" / "components" / "labels" / "impulseModel.ts"
    if ui.exists():  # the explorer's parameter form lists exactly the configuration fields
        listed = re.findall(r"\{ key: '(\w+)'", ui.read_text(encoding="utf-8"))
        assert sorted(listed) == sorted(fields)
    example = root / "backend" / "docs" / "ml" / "impulse_labels.example.json"
    section = json.loads(example.read_text(encoding="utf-8"))["impulse_labels"]
    assert impulse_config_from(section) == ImpulseLabelConfig()  # the example is the defaults
