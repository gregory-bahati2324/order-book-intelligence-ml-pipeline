import math

import pytest

from app.analytics.extended import ExtendedConfig
from app.analytics.features import FeatureConfig, FeatureEngine


def engine(**kw) -> FeatureEngine:
    return FeatureEngine(FeatureConfig(baseline_min_span_ms=10**9,
                                       extended=ExtendedConfig(levels=50, **kw)))


def ladder(mid=10_000.0, n=30, bid_q=1.0, ask_q=1.0, step=1.0):
    return (
        [(mid - 0.5 - i * step, bid_q) for i in range(n)],
        [(mid + 0.5 + i * step, ask_q) for i in range(n)],
    )


def test_band_depth_and_imbalance():
    e = engine()
    e.on_book(1_000, *ladder(bid_q=3.0, ask_q=1.0))
    f = e.snapshot(1_000).features
    # 5 bps of 10_000 = 5.0 price units: levels at 0.5, 1.5, 2.5, 3.5, 4.5 away
    assert f["depth_bid_5bps"] == 15.0 and f["depth_ask_5bps"] == 5.0
    assert f["band_imb_5bps"] == pytest.approx(0.5)


def test_band_depth_is_missing_when_the_level_list_is_truncated():
    e = FeatureEngine(FeatureConfig(extended=ExtendedConfig(levels=20)))
    e.on_book(1_000, *ladder(n=20, step=0.1))
    f = e.snapshot(1_000).features
    assert f["depth_bid_10bps"] is None and f["band_imb_10bps"] is None


def test_depth_slope_micro_and_largest_level():
    e = engine()
    bids, asks = ladder()
    bids[3] = (bids[3][0], 20.0)
    e.on_book(1_000, bids, asks)
    f = e.snapshot(1_000).features
    assert f["depth_slope_ask"] == pytest.approx(20 / 20.0 / 1.0, rel=0.03)  # 20 qty / 19.5 bps
    assert f["largest_bid_dist_bps"] == pytest.approx(3.5)
    assert f["largest_bid_rel"] == pytest.approx(20.0)
    assert f["micro_dev_bps"] == pytest.approx(0.0, abs=1e-9)


def test_returns_and_realized_volatility_use_only_past_books():
    e = engine()
    for i, mid in enumerate([10_000.0, 10_001.0, 10_000.0]):
        e.on_book(1_000 + i * 500, *ladder(mid))
    f = e.snapshot(2_000).features
    assert f["ret_bps_1000"] == pytest.approx(0.0)
    r1, r2 = math.log(10_001 / 10_000), math.log(10_000 / 10_001)
    assert f["rvol_bps_1000"] == pytest.approx(math.sqrt(r1**2 + r2**2) * 1e4)
    assert f["rvol_bps_5000"] is None  # window not yet covered


def test_wall_age_and_replenishment():
    e = engine()
    for ts, q in [(1_000, 30.0), (2_000, 20.0), (3_000, 29.0), (4_000, 29.0)]:
        bids, asks = ladder()
        bids[2] = (bids[2][0], q)
        e.on_book(ts, bids, asks)
    f = e.snapshot(4_000).features
    assert f["bid_wall_max_age_ms"] == 3_000 and f["ask_wall_max_age_ms"] == 0
    assert f["bid_wall_replenish_30000"] == 1.0
    assert f["bid_wall_nearest_bps"] == pytest.approx(2.5)
    assert f["ask_wall_nearest_bps"] is None


def test_large_trade_detection_is_relative_to_prior_trades():
    e = engine(large_trade_min_count=5)
    e.on_book(0, *ladder())
    for i in range(10):
        e.on_trade(100 + i, 10_000.0, 1.0, True)
    e.on_trade(200, 10_000.0, 50.0, False)
    f = e.snapshot(200).features
    assert f["large_trade_count_5000"] == 1.0
    assert f["large_trade_ratio_5000"] == pytest.approx(50 / (60 / 11))
    assert f["buy_count_per_s_5000"] == 2.0 and f["sell_count_per_s_5000"] == 0.2


def test_reset_clears_extended_state():
    e = engine()
    e.on_book(1_000, *ladder())
    e.on_trade(1_000, 10_000.0, 5.0, True)
    e.reset_book()
    e.on_book(9_000, *ladder(10_100.0))
    f = e.snapshot(9_000).features
    assert f["ret_bps_1000"] is None and f["spread_change_bps"] is None
    assert f["buy_count_per_s_5000"] == 0.0
