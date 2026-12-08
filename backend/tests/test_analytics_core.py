import math
import random

import pytest

from app.analytics.imbalance import (
    imbalance_within_bps,
    multi_depth_imbalance,
    order_book_imbalance,
    weighted_imbalance,
)
from app.analytics.microprice import (
    depth_weighted_microprice,
    microprice,
    microprice_deviation,
)
from app.analytics.order_flow import OFIAccumulator, TopOfBook, TradeDelta, ofi_increment
from app.analytics.spread import SpreadTracker, spread_abs, spread_bps
from app.utils.rolling import EwmaStats, RollingWindow

BIDS = [(100.0, 3.0), (99.0, 1.0)]
ASKS = [(101.0, 1.0), (102.0, 3.0)]


# ---------------------------------------------------------------- imbalance


def test_obi_known_answers():
    assert order_book_imbalance(BIDS, ASKS, 1) == pytest.approx(0.5)  # (3-1)/(3+1)
    assert order_book_imbalance(BIDS, ASKS, 2) == pytest.approx(0.0)  # (4-4)/8
    assert order_book_imbalance(BIDS, ASKS, 50) == pytest.approx(0.0)  # n beyond depth is fine


def test_obi_extremes_and_empty():
    assert order_book_imbalance([(100.0, 5.0)], [], 5) == 1.0
    assert order_book_imbalance([], [(101.0, 5.0)], 5) == -1.0
    assert order_book_imbalance([], [], 5) is None
    with pytest.raises(ValueError):
        order_book_imbalance(BIDS, ASKS, 0)


def test_weighted_obi_known_answer():
    # decay = ln 2 -> weights 1, 0.5.  vb = 3 + 0.5, va = 1 + 1.5
    v = weighted_imbalance(BIDS, ASKS, 2, decay=math.log(2))
    assert v == pytest.approx((3.5 - 2.5) / 6.0)
    assert weighted_imbalance(BIDS, ASKS, 2, decay=0.0) == pytest.approx(0.0)
    with pytest.raises(ValueError):
        weighted_imbalance(BIDS, ASKS, 2, decay=-1)


def test_imbalance_within_bps():
    # mid 100.5; +/-100 bps -> [99.495, 101.505]: bids {100:3}, asks {101:1}
    assert imbalance_within_bps(BIDS, ASKS, 100.5, 100) == pytest.approx(0.5)
    assert imbalance_within_bps(BIDS, ASKS, 100.5, 1) is None  # nothing that close
    with pytest.raises(ValueError):
        imbalance_within_bps(BIDS, ASKS, 0, 10)


def test_multi_depth_imbalance_keys():
    out = multi_depth_imbalance(BIDS, ASKS, (1, 2))
    assert out == {1: pytest.approx(0.5), 2: pytest.approx(0.0)}


# ---------------------------------------------------------------- microprice


def test_microprice_known_answer_and_direction():
    # heavy bid (3 vs 1) pulls microprice toward the ask
    assert microprice(100.0, 3.0, 101.0, 1.0) == pytest.approx(100.75)
    assert microprice(100.0, 1.0, 101.0, 3.0) == pytest.approx(100.25)
    assert microprice(100.0, 2.0, 101.0, 2.0) == pytest.approx(100.5)
    assert microprice(100.0, 0.0, 101.0, 0.0) is None
    assert microprice_deviation(100.0, 3.0, 101.0, 1.0) == pytest.approx(0.25)


def test_microprice_deviation_equals_half_spread_times_obi1():
    """The identity that justifies treating microprice and OBI_1 as ONE pressure input."""
    rng = random.Random(3)
    for _ in range(200):
        bp = rng.uniform(50, 150)
        ap = bp + rng.uniform(0.01, 2)
        bq, aq = rng.uniform(0.1, 20), rng.uniform(0.1, 20)
        obi1 = order_book_imbalance([(bp, bq)], [(ap, aq)], 1)
        assert microprice_deviation(bp, bq, ap, aq) == pytest.approx((ap - bp) / 2 * obi1)


def test_depth_weighted_microprice_known_answer():
    bids = [(100.0, 2.0), (99.0, 2.0)]  # vwap 99.5, vol 4
    asks = [(101.0, 1.0), (102.0, 1.0)]  # vwap 101.5, vol 2
    assert depth_weighted_microprice(bids, asks, 2) == pytest.approx((101.5 * 4 + 99.5 * 2) / 6)
    assert depth_weighted_microprice([], asks, 2) is None


# -------------------------------------------------------------------- spread


def test_spread_values_and_tracker():
    assert spread_abs(100.0, 100.5) == pytest.approx(0.5)
    assert spread_bps(100.0, 100.1) == pytest.approx(0.1 / 100.05 * 1e4)
    with pytest.raises(ValueError):
        spread_bps(0.0, 0.0)
    t = SpreadTracker(window_ms=10_000)
    assert t.change is None and t.volatility is None
    for i, s in enumerate((1.0, 1.0, 3.0)):
        t.update(i * 100, 100.0, 100.0 + s)
    assert t.change == pytest.approx(2.0)
    assert t.volatility == pytest.approx(math.sqrt(4 / 3))  # sample std of [1, 1, 3]
    assert t.mean == pytest.approx(5 / 3)


# ----------------------------------------------------------------------- OFI

PREV = TopOfBook(100.0, 5.0, 101.0, 4.0)


@pytest.mark.parametrize(
    ("cur", "expected", "why"),
    [
        (TopOfBook(100.0, 7.0, 101.0, 4.0), 2.0, "bid queue grew"),
        (TopOfBook(100.0, 3.0, 101.0, 4.0), -2.0, "bid queue shrank"),
        (TopOfBook(100.5, 2.0, 101.0, 4.0), 2.0, "bid price up: + new bid qty"),
        (TopOfBook(99.5, 3.0, 101.0, 4.0), -5.0, "bid price down: - old bid qty"),
        (TopOfBook(100.0, 5.0, 100.8, 6.0), -6.0, "ask price down: - new ask qty"),
        (TopOfBook(100.0, 5.0, 101.5, 2.0), 4.0, "ask price up: + old ask qty"),
        (TopOfBook(100.0, 5.0, 101.0, 1.0), 3.0, "ask queue shrank (supply fell)"),
        (TopOfBook(100.0, 5.0, 101.0, 9.0), -5.0, "ask queue grew (supply rose)"),
        (PREV, 0.0, "no change"),
    ],
)
def test_ofi_increment_known_answers(cur, expected, why):
    assert ofi_increment(PREV, cur) == pytest.approx(expected), why


def test_ofi_is_antisymmetric_under_mirror():
    """Swapping bid/ask roles must flip the sign of OFI."""
    rng = random.Random(8)
    for _ in range(200):
        p = TopOfBook(
            100 + rng.choice([-1, 0, 1]),
            rng.randint(1, 9),
            102 + rng.choice([-1, 0, 1]),
            rng.randint(1, 9),
        )
        c = TopOfBook(
            100 + rng.choice([-1, 0, 1]),
            rng.randint(1, 9),
            102 + rng.choice([-1, 0, 1]),
            rng.randint(1, 9),
        )

        def mirror(t):
            return TopOfBook(-t.ask_px, t.ask_qty, -t.bid_px, t.bid_qty)

        assert ofi_increment(mirror(p), mirror(c)) == pytest.approx(-ofi_increment(p, c))


def test_ofi_scaled_is_none_before_any_increment():
    a = OFIAccumulator(window_ms=1_000)
    assert a.scaled(0) is None
    a.update(0, TopOfBook(100.0, 5.0, 101.0, 4.0))
    assert a.scaled(0) is None  # first observation yields no increment
    a.update(100, TopOfBook(100.0, 5.0, 101.0, 4.0))
    assert a.scaled(100) == pytest.approx(0.0)  # observed, and the flow really was zero


def test_ofi_accumulator_window_scaling_and_reset():
    a = OFIAccumulator(window_ms=1_500)
    A = TopOfBook(100.0, 5.0, 101.0, 4.0)
    B = TopOfBook(100.0, 7.0, 101.0, 4.0)  # +2
    C = TopOfBook(100.0, 7.0, 101.0, 1.0)  # +3
    assert a.update(0, A) is None  # first observation has nothing to compare with
    assert a.update(1_000, B) == pytest.approx(2.0)
    assert a.update(2_000, C) == pytest.approx(3.0)
    assert a.value(2_000) == pytest.approx(5.0)
    # window (cutoff 500): OFI entries at t=1000 and t=2000; depth entries (5.5, 4.0)
    assert a.scaled(2_000) == pytest.approx(5.0 / ((5.5 + 4.0) / 2))
    assert a.value(2_600) == pytest.approx(3.0)  # the +2 at t=1000 has aged out
    assert a.scaled(10_000) is None  # nothing left in the window: no evidence, not zero
    a.reset()
    assert a.update(3_000, A) is None  # no increment bridges a reset


# --------------------------------------------------------------- trade delta


def test_trade_delta_windows_and_cvd():
    td = TradeDelta(window_ms=1_000)
    td.add_trade(0, 2.0, True)
    td.add_trade(500, 1.0, False)
    td.add_trade(900, 1.0, True)
    assert td.buy_volume(900) == 3.0 and td.sell_volume(900) == 1.0
    assert td.delta(900) == 2.0
    assert td.delta_ratio(900) == pytest.approx(0.5)
    assert td.cvd == pytest.approx(2.0)
    assert td.trade_count(900) == 3
    # at t=1200 the first buy (t=0) has expired
    assert td.buy_volume(1_200) == 1.0 and td.delta_ratio(1_200) == pytest.approx(0.0)
    assert td.delta_ratio(5_000) is None  # empty window
    assert td.cvd == pytest.approx(2.0)  # cumulative delta is NOT windowed
    with pytest.raises(ValueError):
        td.add_trade(1, 0.0, True)


# ------------------------------------------------------------------- rolling


def test_rolling_window_sum_expiry_and_std():
    w = RollingWindow(1_000)
    w.add(0, 1.0)
    w.add(500, 2.0)
    w.add(1_000, 3.0)  # cutoff = 0 -> the item at t=0 expires (boundary is exclusive)
    assert w.sum == pytest.approx(5.0) and len(w) == 2
    assert w.mean() == pytest.approx(2.5)
    assert w.std() == pytest.approx(math.sqrt(0.5))
    w.expire(10_000)
    assert len(w) == 0 and w.sum == 0.0 and w.mean() is None and w.std() is None
    with pytest.raises(ValueError):
        RollingWindow(0)


def test_rolling_window_has_no_float_drift():
    w = RollingWindow(100)
    rng = random.Random(1)
    for i in range(20_000):
        w.add(i, rng.random() * 1e6)
    w.expire(10**9)
    assert w.sum == 0.0


def test_ewma_zscore_needs_baseline_and_variance():
    e = EwmaStats(alpha=0.1)
    assert e.zscore(5.0) is None
    for x in (1.0, 1.0, 1.0):
        e.update(x)
    assert e.zscore(5.0) is None  # zero variance -> undefined, not infinite
    for x in (0.0, 2.0) * 20:
        e.update(x)
    z = e.zscore(1.0 + 10.0)
    assert z is not None and z > 5
    assert e.zscore(e.mean) == pytest.approx(0.0)
    with pytest.raises(ValueError):
        EwmaStats(alpha=0)
