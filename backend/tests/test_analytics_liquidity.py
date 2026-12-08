import pytest

from app.analytics.absorption import (
    AbsorptionConfig,
    detect_absorption,
    detect_sweep,
    levels_consumed,
)
from app.analytics.liquidity import (
    LiquidityTracker,
    center_of_mass_bps,
    concentration,
    find_walls,
    side_change,
)


def ladder(best: float, step: float, qtys: list[float], down: bool) -> list[tuple[float, float]]:
    sign = -1 if down else 1
    return [(round(best + sign * step * i, 6), q) for i, q in enumerate(qtys)]


# ---------------------------------------------------------------- side_change


def test_side_change_addition():
    prev = [(100.0, 5.0), (99.0, 3.0), (98.0, 2.0)]
    cur = [(100.0, 8.0), (99.0, 3.0), (98.0, 2.0)]
    ch = side_change(prev, cur, "bid")
    assert (ch.added, ch.withdrawn, ch.executed, ch.net) == (3.0, 0.0, 0.0, 3.0)


def test_side_change_splits_executed_from_withdrawn():
    prev = [(100.0, 5.0), (99.0, 3.0), (98.0, 2.0)]
    cur = [(100.0, 2.0), (99.0, 3.0), (98.0, 2.0)]
    ch = side_change(prev, cur, "bid", executed={100.0: 2.0})
    assert ch.executed == 2.0 and ch.withdrawn == 1.0 and ch.added == 0.0 and ch.net == -3.0
    # execution larger than the decrease is capped at the decrease
    ch = side_change(prev, cur, "bid", executed={100.0: 99.0})
    assert ch.executed == 3.0 and ch.withdrawn == 0.0
    # no execution info: everything counts as withdrawn
    assert side_change(prev, cur, "bid").withdrawn == 3.0


def test_side_change_ignores_levels_sliding_into_the_window_bids():
    prev = [(100.0, 5.0), (99.0, 3.0), (98.0, 2.0)]
    cur = [(99.0, 3.0), (98.0, 2.0), (97.0, 4.0)]  # best bid vanished, a new 97 level appears
    ch = side_change(prev, cur, "bid")
    assert ch.added == 0.0  # 97 is outside the region both windows cover
    assert ch.withdrawn == 5.0  # the vanished 100 level is real


def test_side_change_ignores_levels_sliding_into_the_window_asks():
    prev = [(101.0, 2.0), (102.0, 2.0), (103.0, 2.0)]
    cur = [(102.0, 2.0), (103.0, 2.0), (104.0, 9.0)]  # best ask lifted; 104 slides in
    ch = side_change(prev, cur, "ask", executed={101.0: 2.0})
    assert ch.added == 0.0 and ch.executed == 2.0 and ch.withdrawn == 0.0


def test_side_change_edge_cases():
    assert side_change([], [(1.0, 1.0)], "bid").net == 0.0
    with pytest.raises(ValueError):
        side_change([(1.0, 1.0)], [(1.0, 1.0)], "left")


# --------------------------------------------------- concentration / walls / COM


def test_concentration_known_answers():
    c = concentration([(100.0, 1.0), (99.0, 1.0), (98.0, 2.0)], 3)
    assert c["hhi"] == pytest.approx(0.375) and c["top_share"] == pytest.approx(0.5)
    even = concentration([(float(i), 1.0) for i in range(1, 5)], 4)
    assert even["hhi"] == pytest.approx(0.25)  # 1/n: perfectly even
    assert concentration([], 5) is None
    assert concentration([(1.0, 0.0)], 5) is None


def test_find_walls():
    levels = [(100.0 - i, 1.0) for i in range(9)] + [(91.0, 10.0)]
    walls = find_walls(levels, mid=100.0, n=20, ratio=3.0)
    assert len(walls) == 1
    w = walls[0]
    assert (
        w.price == 91.0 and w.ratio == pytest.approx(10.0) and w.distance_bps == pytest.approx(900)
    )
    assert find_walls(levels[:4], 100.0, min_levels=5) == []  # too few levels to judge
    assert find_walls([(100.0 - i, 1.0) for i in range(10)], 100.0) == []  # nothing stands out


def test_center_of_mass_bps():
    assert center_of_mass_bps([(99.0, 1.0), (98.0, 1.0)], mid=100.0, n=2) == pytest.approx(-150.0)
    assert center_of_mass_bps([], 100.0, 5) is None


# --------------------------------------------------------------------- tracker


def test_tracker_first_update_has_no_changes_then_diffs():
    t = LiquidityTracker(n_levels=5)
    bids = ladder(100.0, 1.0, [1, 1, 1, 1, 1], down=True)
    asks = ladder(101.0, 1.0, [1, 1, 1, 1, 1], down=False)
    u = t.update(0, bids, asks)
    assert u.bid_change is None and u.ask_change is None
    bids2 = ladder(100.0, 1.0, [4, 1, 1, 1, 1], down=True)
    u = t.update(100, bids2, asks)
    assert u.bid_change.added == 3.0 and u.ask_change.added == 0.0
    assert t.update(200, [], asks).bid_change is None  # empty side: ignored safely


def test_tracker_wall_persistence_lifecycle():
    t = LiquidityTracker(n_levels=10, wall_ratio=3.0, wall_min_age_ms=5_000)
    asks = ladder(101.0, 1.0, [1] * 10, down=False)

    def bids(wall: bool):
        q = [1.0] * 10
        if wall:
            q[4] = 20.0
        return ladder(100.0, 1.0, q, down=True)

    assert t.update(0, bids(True), asks).persistent_bid_walls == []
    u = t.update(3_000, bids(True), asks)
    assert len(u.bid_walls) == 1 and u.persistent_bid_walls == []
    u = t.update(6_000, bids(True), asks)
    assert len(u.persistent_bid_walls) == 1 and u.persistent_bid_walls[0].price == 96.0
    u = t.update(7_000, bids(False), asks)  # wall pulled
    assert u.bid_walls == [] and u.persistent_bid_walls == []
    u = t.update(8_000, bids(True), asks)  # re-appears: the age clock restarts
    assert len(u.bid_walls) == 1 and u.persistent_bid_walls == []


def test_tracker_flags_unusual_addition_after_warmup():
    t = LiquidityTracker(n_levels=5, unusual_z=4.0, warmup=10)
    asks = ladder(101.0, 1.0, [1, 1, 1, 1, 1], down=False)
    for i in range(40):  # baseline: a level toggling 3 <-> 4 (added alternates 1, 0)
        q = 4.0 if i % 2 else 3.0
        t.update(i * 100, ladder(100.0, 1.0, [q, 1, 1, 1, 1], down=True), asks)
    quiet = t.update(5_000, ladder(100.0, 1.0, [3.0, 1, 1, 1, 1], down=True), asks)
    assert quiet.unusual == []
    spike = t.update(5_100, ladder(100.0, 1.0, [60.0, 1, 1, 1, 1], down=True), asks)
    assert "bid_addition_spike" in spike.unusual


def test_tracker_no_flags_during_warmup():
    t = LiquidityTracker(n_levels=5, unusual_z=2.0, warmup=100)
    asks = ladder(101.0, 1.0, [1] * 5, down=False)
    for i in range(20):
        t.update(i, ladder(100.0, 1.0, [3.0 + (i % 2), 1, 1, 1, 1], down=True), asks)
    assert t.update(100, ladder(100.0, 1.0, [500.0, 1, 1, 1, 1], down=True), asks).unusual == []


def test_tracker_migration_sign_and_reset():
    t = LiquidityTracker(n_levels=20)
    t.update(0, [(99.0, 1.0)], [(101.0, 1.0)])  # combined COM = 0 bps
    u = t.update(100, [(99.0, 1.0)], [(101.0, 3.0)])  # (-100*1 + 100*3)/4 = +50 bps
    assert u.migration_bps == pytest.approx(50.0)
    t.reset()
    assert t.update(200, [(99.0, 1.0)], [(101.0, 3.0)]).migration_bps is None


# ----------------------------------------------------------------- absorption


def test_absorption_buy_side_known_score():
    s = detect_absorption(90, 10, 20, 0.1, passive_before=100, passive_after=95)
    assert s.side == "ask_absorption" and s.book_confirmation is True
    assert s.dominance == pytest.approx(0.8) and s.volume_multiple == pytest.approx(5.0)
    expected = 0.4 * (5 / 6) + 0.3 * 0.8 + 0.3 * (1 - 0.1 / 0.5)
    assert s.score == pytest.approx(expected)


def test_absorption_confirmation_factors():
    base = detect_absorption(90, 10, 20, 0.1, 100, 95).score
    unknown = detect_absorption(90, 10, 20, 0.1).score
    contradicted = detect_absorption(90, 10, 20, 0.1, 100, 30)
    assert contradicted.book_confirmation is False
    assert unknown == pytest.approx(base * 0.8)
    assert contradicted.score == pytest.approx(base * 0.5)


def test_absorption_sell_side_and_reversal():
    s = detect_absorption(10, 90, 20, -0.1, 100, 100)
    assert s.side == "bid_absorption" and s.signed_move_bps == pytest.approx(0.1)
    rev = detect_absorption(10, 90, 20, +1.0, 100, 100)  # price rose despite heavy selling
    assert rev.side == "bid_absorption" and rev.signed_move_bps == pytest.approx(-1.0)
    assert rev.score > s.score  # no follow-through at all scores higher


@pytest.mark.parametrize(
    "args",
    [
        (90, 10, 20, 2.0),  # price followed through
        (20, 10, 20, 0.0),  # volume only 1.5x baseline
        (55, 45, 5, 0.0),  # not one-sided
        (0, 0, 20, 0.0),  # no trades
        (90, 10, 0, 0.0),  # no baseline
    ],
)
def test_absorption_rejections(args):
    assert detect_absorption(*args) is None


def test_absorption_respects_config():
    cfg = AbsorptionConfig(min_volume_multiple=10.0)
    assert detect_absorption(90, 10, 20, 0.0, cfg=cfg) is None  # 5x < 10x


# ---------------------------------------------------------------------- sweep


def test_levels_consumed():
    asks = [(101.0, 1.0), (102.0, 1.0), (103.0, 1.0), (104.0, 1.0)]
    bids = [(100.0, 1.0), (99.0, 1.0), (98.0, 1.0)]
    assert levels_consumed(asks, 103.5, "ask") == 3
    assert levels_consumed(asks, 101.0, "ask") == 0
    assert levels_consumed(bids, 98.5, "bid") == 2
    with pytest.raises(ValueError):
        levels_consumed(bids, 1.0, "x")


def test_sweep_buy_and_sell():
    asks = [(101.0, 1.0), (102.0, 1.0), (103.0, 1.0), (104.0, 1.0)]
    bids = [(100.0, 1.0), (99.0, 1.0), (98.0, 1.0)]
    s = detect_sweep(80, 20, 20, 2.0, asks, 104.5, bids, 99.5)
    assert s.side == "buy_sweep" and s.levels_consumed == 4
    assert s.score == pytest.approx(0.4 * (4 / 6) + 0.3 * 1.0 + 0.3 * 1.0)
    s = detect_sweep(20, 80, 20, -2.0, asks, 100.5, bids, 96.5)
    assert s.side == "sell_sweep" and s.levels_consumed == 3
    assert detect_sweep(80, 20, 20, 2.0, asks, 101.5, bids, 99.5) is None  # only 1 level taken
    assert detect_sweep(80, 20, 20, 0.2, asks, 104.5, bids, 99.5) is None  # too little move
    assert detect_sweep(55, 45, 20, 2.0, asks, 104.5, bids, 99.5) is None  # not one-sided
    assert detect_sweep(80, 20, 200, 2.0, asks, 104.5, bids, 99.5) is None  # ordinary volume
