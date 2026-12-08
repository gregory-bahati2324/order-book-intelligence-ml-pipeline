import math
import random

import pytest

from app.analytics.features import FeatureConfig, FeatureEngine
from app.analytics.pressure import (
    DEFAULT_WEIGHTS,
    PressureConfig,
    PressureInputs,
    PressureTracker,
    compute_pressure,
)

# ------------------------------------------------------------------ pressure


def test_default_weights_sum_to_one():
    assert sum(DEFAULT_WEIGHTS.values()) == pytest.approx(1.0)


def bullish_inputs(**kw):
    base = dict(
        obi_1=0.6, obi_5=0.4, obi_10=0.4, obi_20=0.4,
        ofi_scaled=1.0, trade_delta_ratio=0.5, trade_count=10, momentum_bps=2.0, spread_bps=1.0,
    )  # fmt: skip
    base.update(kw)
    return PressureInputs(**base)


def test_pressure_known_answer_all_bullish():
    r = compute_pressure(1_000, bullish_inputs())
    expected = 0.2 * 0.4 + 0.15 * 0.6 + 0.3 * math.tanh(1.0) + 0.25 * 0.5 + 0.1 * math.tanh(1.0)
    assert r.score == pytest.approx(expected)
    assert r.direction == "bullish" and r.strength == pytest.approx(expected)
    assert r.quality == pytest.approx(1.0)  # complete data, every group agrees
    assert set(r.contributions) == set(DEFAULT_WEIGHTS)
    assert sum(c.contribution for c in r.contributions.values()) == pytest.approx(r.score)
    assert sum(c.weight for c in r.contributions.values()) == pytest.approx(1.0)


def test_pressure_is_symmetric_for_bearish_mirror():
    bull = compute_pressure(0, bullish_inputs())
    bear = compute_pressure(
        0,
        bullish_inputs(
            obi_1=-0.6, obi_5=-0.4, obi_10=-0.4, obi_20=-0.4,
            ofi_scaled=-1.0, trade_delta_ratio=-0.5, momentum_bps=-2.0,
        ),
    )  # fmt: skip
    assert bear.direction == "bearish" and bear.score == pytest.approx(-bull.score)
    assert bear.quality == pytest.approx(bull.quality)


def test_pressure_neutral_and_threshold_boundary():
    flat = PressureInputs(
        obi_1=0.0, obi_5=0.0, obi_10=0.0, obi_20=0.0, ofi_scaled=0.0,
        trade_delta_ratio=0.0, trade_count=10, momentum_bps=0.0,
    )  # fmt: skip
    r = compute_pressure(0, flat)
    assert r.direction == "neutral" and r.score == 0.0 and r.quality == pytest.approx(1.0)
    cfg = PressureConfig(neutral_threshold=0.2)
    just_below = compute_pressure(0, PressureInputs(obi_1=0.19), cfg)
    at = compute_pressure(0, PressureInputs(obi_1=0.2), cfg)
    assert just_below.direction == "neutral" and at.direction == "bullish"


def test_pressure_renormalizes_over_available_groups_and_lowers_quality():
    r = compute_pressure(0, PressureInputs(obi_1=0.5, ofi_scaled=0.0))
    # top_of_book weight .15, order_flow .30 -> renormalized .3333 / .6667
    assert r.score == pytest.approx(0.5 / 3)
    assert r.direction == "bullish"
    assert r.contributions["top_of_book"].weight == pytest.approx(1 / 3)
    completeness, agreement = 0.45, 1 / 3  # only top_of_book agrees (OFI value is 0)
    assert r.quality == pytest.approx(completeness * agreement)


def test_correlated_depth_inputs_are_averaged_not_summed():
    one = compute_pressure(0, PressureInputs(obi_5=0.5))
    three = compute_pressure(0, PressureInputs(obi_5=0.5, obi_10=0.5, obi_20=0.5))
    assert three.score == pytest.approx(one.score)  # repeating a collinear input adds nothing
    assert list(three.contributions) == ["book_depth"]


def test_trade_flow_excluded_with_too_few_trades():
    r = compute_pressure(0, bullish_inputs(trade_count=2))
    assert "trade_flow" not in r.contributions
    assert r.quality < 1.0  # completeness dropped


def test_wide_spread_penalizes_quality_only():
    ok = compute_pressure(0, bullish_inputs(spread_bps=1.0))
    wide = compute_pressure(0, bullish_inputs(spread_bps=10.0))
    assert wide.score == pytest.approx(ok.score)
    assert wide.quality == pytest.approx(ok.quality * 0.5)


def test_pressure_unavailable_when_unsynced_or_empty():
    r = compute_pressure(0, bullish_inputs(synced=False))
    assert r.direction == "unavailable" and r.labels == ["book_not_synced"] and r.quality == 0.0
    r = compute_pressure(0, PressureInputs())
    assert r.direction == "unavailable" and r.labels == ["no_data"]


def test_pressure_tracker_trend_labels():
    def run(a, b):
        t = PressureTracker()
        t.update(0, PressureInputs(obi_1=a))
        return t.update(1_000, PressureInputs(obi_1=b)).labels

    assert "increasing_buying_pressure" in run(0.2, 0.5)
    assert "weakening_buying_pressure" in run(0.6, 0.3)
    assert "increasing_selling_pressure" in run(-0.2, -0.6)
    assert "weakening_selling_pressure" in run(-0.6, -0.3)
    stable = run(0.4, 0.42)
    assert not any(
        "pressure" in x and x != "" and x.split("_")[0] in ("increasing", "weakening")
        for x in stable
    )


def test_pressure_tracker_window_and_unavailable_reset():
    t = PressureTracker(PressureConfig(trend_window_ms=2_000))
    t.update(0, PressureInputs(obi_1=0.2))
    t.update(10_000, PressureInputs(obi_1=0.2))  # old sample aged out of the window
    labels = t.update(10_500, PressureInputs(obi_1=0.5)).labels
    assert "increasing_buying_pressure" in labels
    t.update(11_000, PressureInputs(synced=False))
    assert not any(
        x.startswith(("increasing", "weakening"))
        for x in t.update(11_100, PressureInputs(obi_1=0.9)).labels
    )  # history cleared by the outage


# ------------------------------------------------------------ feature engine


def make_book(mid: float, bid_q: float, ask_q: float, levels: int = 25, tick: float = 0.5):
    best_bid, best_ask = mid - tick / 2, mid + tick / 2
    bids = [(best_bid - i * tick, bid_q) for i in range(levels)]
    asks = [(best_ask + i * tick, ask_q) for i in range(levels)]
    return bids, asks


def test_snapshot_is_none_before_any_book():
    assert FeatureEngine().snapshot(0) is None


def test_balanced_book_features():
    e = FeatureEngine()
    assert e.on_book(0, *make_book(100.0, 2.0, 2.0))
    s = e.snapshot(0)
    f = s.features
    assert f["mid"] == 100.0 and f["spread"] == pytest.approx(0.5)
    assert f["spread_bps"] == pytest.approx(0.5 / 100.0 * 1e4)
    assert f["microprice"] == pytest.approx(100.0) and f["microprice_dev"] == pytest.approx(0.0)
    for n in (1, 5, 10, 20):
        assert f[f"obi_{n}"] == pytest.approx(0.0)
    assert f["ofi_5000"] == 0.0 and s.flags == []
    assert s.pressure.direction == "neutral"


def test_bid_heavy_book_is_bullish_with_exact_microprice():
    e = FeatureEngine()
    e.on_book(0, *make_book(100.0, 3.0, 1.0))
    s = e.snapshot(0)
    f = s.features
    assert f["obi_1"] == pytest.approx(0.5) and f["obi_20"] == pytest.approx(0.5)
    assert f["microprice_dev"] == pytest.approx(0.5 / 2 * 0.5)  # (spread/2) * OBI_1
    assert s.pressure.direction == "bullish"
    assert s.pressure.score == pytest.approx(0.5)  # only depth + top-of-book available
    # completeness 0.35 x agreement 1.0 x spread factor 0.3 (this toy book's 50 bps spread
    # exceeds max_spread_bps=5, so the penalty hits its floor)
    assert s.pressure.quality == pytest.approx(0.35 * 0.3)


def test_ofi_trade_flow_and_pressure_build_together():
    e = FeatureEngine()
    for i in range(12):
        t = i * 200
        e.on_book(t, *make_book(100.0, 2.0 + i, 2.0))  # bid queue growing
        e.on_trade(t, 100.25, 1.0, True)  # aggressive buys at the ask
    s = e.snapshot(2_400)
    f = s.features
    assert f["ofi_5000"] > 0 and f["ofi_scaled_5000"] > 0
    assert f["delta_ratio_5000"] == pytest.approx(1.0) and f["cvd"] == pytest.approx(12.0)
    assert f["trades_5000"] == 12.0 and f["trades_per_s"] > 0 and f["book_events_per_s"] > 0
    assert s.pressure.direction == "bullish"
    assert {"order_flow", "trade_flow", "book_depth", "top_of_book"} <= set(
        s.pressure.contributions
    )


def test_executed_volume_is_attributed_in_liquidity_features():
    e = FeatureEngine()
    e.on_book(0, *make_book(100.0, 5.0, 5.0))
    e.on_trade(10, 99.75, 3.0, False)  # aggressive sell hits the best bid (99.75)
    bids, asks = make_book(100.0, 5.0, 5.0)
    bids[0] = (bids[0][0], 2.0)  # best bid shrank by exactly the executed 3
    e.on_book(100, bids, asks)
    f = e.snapshot(100).features
    assert f["liq_bid_executed_5000"] == pytest.approx(3.0)
    assert f["liq_bid_withdrawn_5000"] == pytest.approx(0.0)


def test_reset_book_prevents_ofi_across_a_gap():
    def run(do_reset: bool) -> float:
        e = FeatureEngine()
        e.on_book(0, *make_book(100.0, 5.0, 5.0))
        if do_reset:
            e.reset_book()
        e.on_book(100, *make_book(105.0, 1.0, 9.0))  # a wildly different book after a "gap"
        return e.snapshot(100).features["ofi_1000"]

    assert run(False) != 0.0
    assert run(True) == 0.0


def test_crossed_or_empty_books_are_rejected():
    e = FeatureEngine()
    assert e.on_book(0, *make_book(100.0, 1.0, 1.0))
    assert not e.on_book(1, [(101.0, 1.0)], [(100.0, 1.0)])  # crossed
    assert not e.on_book(2, [], [(100.0, 1.0)])
    assert e.snapshot(2).features["mid"] == 100.0  # last good state retained


def test_snapshot_before_baseline_is_ready_never_signals():
    e = FeatureEngine()
    for i in range(10):
        e.on_book(i * 100, *make_book(100.0, 2.0, 2.0))
        e.on_trade(i * 100, 100.25, 500.0, True)  # huge volume, but no baseline history yet
    s = e.snapshot(1_000)
    assert s.absorption is None and s.sweep is None


def _warm_engine(until_ms: int = 70_000) -> FeatureEngine:
    """70 s of calm: a book update every 500 ms and one 1-lot buy per second."""
    e = FeatureEngine()
    for t in range(0, until_ms + 1, 500):
        e.on_book(t, *make_book(100.0, 2.0, 2.0))
        if t % 1_000 == 0 and t > 0:
            e.on_trade(t, 100.25, 1.0, True)
    return e


def test_absorption_detected_when_heavy_buying_does_not_move_price():
    e = _warm_engine()
    for t in range(71_000, 75_001, 1_000):  # five 20-lot aggressive buys, price does not move
        e.on_trade(t, 100.25, 20.0, True)
    for t in range(70_500, 75_001, 500):
        e.on_book(t, *make_book(100.0, 2.0, 2.0))  # ask side holds/replenishes
    s = e.snapshot(75_000)
    assert s.absorption is not None and s.absorption.side == "ask_absorption"
    assert s.absorption.book_confirmation is True
    assert "ask_absorption" in s.flags and "ask_absorption" in s.pressure.labels
    assert s.sweep is None


def test_sweep_detected_when_buying_walks_the_book():
    e = _warm_engine()
    for t in range(71_000, 75_001, 1_000):
        e.on_trade(t, 101.0, 20.0, True)
    for t in range(70_500, 72_501, 500):
        e.on_book(t, *make_book(100.0, 2.0, 2.0))
    for t in range(73_000, 75_001, 500):  # the three nearest ask levels are gone, price jumps
        e.on_book(t, *make_book(101.5, 2.0, 2.0))
    s = e.snapshot(75_000)
    assert s.sweep is not None and s.sweep.side == "buy_sweep"
    assert s.sweep.levels_consumed >= 3 and s.sweep.move_bps > 100
    assert s.absorption is None  # price followed through
    assert "buy_sweep" in s.flags


def test_engine_is_deterministic():
    def run() -> list:
        rng = random.Random(42)
        e = FeatureEngine()
        out, mid = [], 100.0
        for i in range(600):
            t = i * 100
            mid += rng.choice([-0.5, 0.0, 0.0, 0.5])
            e.on_book(t, *make_book(mid, rng.uniform(0.5, 6), rng.uniform(0.5, 6)))
            if rng.random() < 0.5:
                e.on_trade(t, mid, rng.uniform(0.1, 3), rng.random() < 0.5)
            if i % 10 == 0:
                s = e.snapshot(t)
                out.append((s.features, s.pressure.score, s.pressure.quality, tuple(s.flags)))
        return out

    assert run() == run()


def test_feature_invariants_on_random_market():
    rng = random.Random(5)
    e = FeatureEngine(FeatureConfig(baseline_min_span_ms=5_000))
    mid = 100.0
    for i in range(3_000):
        t = i * 100
        mid = max(10.0, mid + rng.choice([-0.5, 0.0, 0.0, 0.5]))
        e.on_book(t, *make_book(mid, rng.uniform(0.1, 9), rng.uniform(0.1, 9)))
        if rng.random() < 0.6:
            e.on_trade(t, mid, rng.uniform(0.01, 5), rng.random() < 0.5)
        if i % 5 == 0:
            s = e.snapshot(t)
            f = s.features
            for n in (1, 5, 10, 20):
                assert -1.0 <= f[f"obi_{n}"] <= 1.0
            assert f["best_bid"] < f["microprice"] < f["best_ask"]
            assert f["spread"] > 0
            assert -1.0 <= s.pressure.score <= 1.0 and 0.0 <= s.pressure.quality <= 1.0
            assert s.pressure.strength == pytest.approx(abs(s.pressure.score))
            for w in (1_000, 5_000, 30_000):
                assert f[f"buy_vol_{w}"] >= 0 and f[f"sell_vol_{w}"] >= 0
                r = f[f"delta_ratio_{w}"]
                assert r is None or -1.0 <= r <= 1.0
