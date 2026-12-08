import math
import pickle
from dataclasses import replace

import pytest

from app.analytics.features import FeatureConfig, FeatureEngine
from app.exchanges.binance.models import DepthSnapshot
from app.ml.feature_schema import EXCLUDED, MASK, column_names, feature_specs
from app.ml.replay import Baseline, Exclusion, ReplayEngine
from app.orderbook.engine import OrderBook
from tests.ml_helpers import T0, Market, fingerprint, replay, small_config, valid_observations


@pytest.fixture(scope="module")
def market():
    return Market.run(900)


def test_baseline_loading_and_book_matches_truth(market):
    engine, out = replay(market)
    book = engine.sync.synced_book()
    assert book.top_bids(1000) == market.book.top_bids(1000)
    assert book.top_asks(1000) == market.book.top_asks(1000)
    assert engine.stats["synchronizations"] == 1 and len(out.segments) == 1
    assert out.segments[0].end_reason == "end_of_data"
    assert out.segments[0].valid_end_ms == market.depths[-1].event_time_ms
    assert engine.stats["depth_events_applied"] == len(market.depths)


def test_grid_timestamps_are_aligned_ordered_and_causal(market):
    _, out = replay(market)
    ts = [o.ts_ms for o in out.observations]
    assert all(t % 100 == 0 for t in ts)
    assert all(b - a == 100 for a, b in zip(ts, ts[1:], strict=False))
    assert all(o.book_event_ms <= o.ts_ms and o.book_age_ms >= 0 for o in out.observations)
    assert [o.warm for o in out.observations] == [
        o.ts_ms - out.segments[0].start_ms >= 30_000 for o in out.observations
    ]


def test_replay_is_deterministic_and_independent_of_batching(market):
    reference = fingerprint(replay(market)[1])
    assert fingerprint(replay(market)[1]) == reference
    assert fingerprint(replay(market, chunk_ms=7_000)[1]) == reference


def test_checkpoint_restore_continues_identically(market):
    cfg = small_config()
    cut = T0 + 45_000
    first = ReplayEngine("BTCUSDT", cfg, market.baselines)
    first.feed([d for d in market.depths if d.event_time_ms < cut],
               [t for t in market.trades if t.event_time_ms < cut])
    head = first.take_output()
    restored = pickle.loads(pickle.dumps(first))
    restored.set_baselines(market.baselines)
    restored.feed([d for d in market.depths if d.event_time_ms >= cut],
                  [t for t in market.trades if t.event_time_ms >= cut])
    restored.finish()
    tail = restored.take_output()
    whole = replay(market, cfg)[1]
    head.observations += tail.observations
    head.path += tail.path
    head.segments += tail.segments
    assert fingerprint(head) == fingerprint(whole)


def test_no_future_information_in_features(market):
    """Observations up to a cut are identical whether or not later data exists."""
    cut = T0 + 60_000
    _, full = replay(market)
    _, part = replay(
        market,
        depths=[d for d in market.depths if d.event_time_ms <= cut],
        trades=[t for t in market.trades if t.event_time_ms <= cut],
    )
    a = [(o.ts_ms, o.values) for o in full.observations if o.ts_ms < cut]
    b = [(o.ts_ms, o.values) for o in part.observations if o.ts_ms < cut]
    assert repr(a) == repr(b) and len(a) > 500


def test_trade_published_after_the_decision_time_is_not_visible(market):
    t = market.trades[400]
    late = replace(t, event_time_ms=t.event_time_ms + 5_000)  # same trade time, late publish
    trades = [late if x.trade_id == t.trade_id else x for x in market.trades]
    _, a = replay(market)
    _, b = replay(market, trades=trades)
    names = [s.name for s in feature_specs(small_config().features)]
    j = names.index("buy_vol_30000" if t.aggressor.value == "buy" else "sell_vol_30000")
    at = (t.event_time_ms // 100 + 1) * 100
    va = next(o for o in a.observations if o.ts_ms == at).values[j]
    vb = next(o for o in b.observations if o.ts_ms == at).values[j]
    assert va - vb == pytest.approx(t.quantity)


def test_depth_gap_ends_segment_and_resynchronizes_from_next_baseline():
    m = Market(seed=5)
    m.baseline()
    for i in range(900):
        m.step()
        if i == 520:
            m.baseline()  # the live collector's resync snapshot
    depths = m.depths[:500] + m.depths[505:]  # five events lost
    engine, out = replay(m, depths=depths)
    assert engine.stats["depth_sequence_gaps"] == 1
    assert [s.end_reason for s in out.segments] == ["depth_sequence_gap", "end_of_data"]
    first, second = out.segments
    assert first.valid_end_ms == m.depths[499].event_time_ms
    assert second.start_ms >= m.depths[520].event_time_ms
    for o in valid_observations(out):
        assert not first.valid_end_ms < o.ts_ms < second.start_ms
    restart = [o for o in out.observations if o.segment_id == second.segment_id]
    assert not restart[0].warm  # fresh engine: warm-up starts again
    names = [s.name for s in feature_specs(small_config().features)]
    assert restart[0].values[names.index("buy_vol_30000")] < 20  # nothing bridged
    assert math.isnan(restart[0].values[names.index("ofi_scaled_30000")])
    assert engine.sync.synced_book().top_bids(1000) == m.book.top_bids(1000)


def test_gap_without_later_baseline_stays_invalid():
    m = Market.run(600)
    engine, out = replay(m, depths=m.depths[:300] + m.depths[302:])
    assert len(out.segments) == 1 and engine.stats["ended_without_usable_baseline"] == 1
    assert max(o.ts_ms for o in valid_observations(out)) <= m.depths[299].event_time_ms


def test_stale_snapshot_is_skipped_for_the_next_one():
    m = Market(seed=8)
    old = Baseline(T0 * 1_000_000, DepthSnapshot("BTCUSDT", 10, 0, 0, ((1.0, 1.0),),
                                                 ((2.0, 1.0),)))
    m.baseline()
    for _ in range(100):
        m.step()
    engine, _ = replay(m, baselines=[old, *m.baselines])
    assert engine.stats["baselines_unusable"] == 1
    assert engine.sync.synced_book().top_asks(100) == m.book.top_asks(100)


def test_missing_trades_split_the_segment_without_losing_the_book(market):
    trades = market.trades[:600] + market.trades[610:]
    engine, out = replay(market, trades=trades)
    assert engine.stats["trade_id_gaps"] == 1 and engine.stats["trades_missing"] == 10
    assert [s.end_reason for s in out.segments] == ["missing_trades", "end_of_data"]
    assert out.segments[0].valid_end_ms <= market.trades[599].event_time_ms
    assert engine.stats["synchronizations"] == 1


def test_duplicates_are_ignored(market):
    _, reference = replay(market)
    engine, out = replay(market, depths=market.depths + market.depths[100:110],
                         trades=market.trades + market.trades[100:110])
    assert engine.stats["depth_duplicates"] == 10 and engine.stats["trade_duplicates"] == 10
    assert fingerprint(out) == fingerprint(reference)


def test_crossed_book_is_rejected_and_recovered():
    m = Market(seed=9)
    m.baseline()
    for i in range(300):
        m.step()
        if i == 200:
            m.baseline()
    bad = m.depths[150]
    depths = list(m.depths)
    depths[150] = replace(bad, bids=(*bad.bids, (999_999.0, 1.0)))
    engine, out = replay(m, depths=depths)
    assert engine.stats["crossed_or_empty_book"] == 1
    assert out.segments[0].end_reason == "crossed_or_empty_book"
    assert out.segments[0].valid_end_ms == m.depths[149].event_time_ms
    assert engine.sync.synced_book() is not None


def test_storage_loss_window_is_excluded(market):
    e = Exclusion(T0 + 40_000, T0 + 50_000, "storage_loss_trades")
    _, out = replay(market, exclusions=[e])
    assert [s.end_reason for s in out.segments] == ["storage_loss_trades", "end_of_data"]
    assert not [o for o in valid_observations(out) if e.start_ms <= o.ts_ms <= e.end_ms]


def test_silent_book_produces_no_stale_observations():
    m = Market.run(100)
    m.t += 30_000  # nothing at all for 30 s, but sequence ids stay continuous
    for _ in range(100):
        m.step()
    engine, out = replay(m)
    assert max(o.book_age_ms for o in out.observations) <= 1_000
    assert engine.stats["grid_points_stale_book"] > 250


def test_engine_default_output_unchanged_and_extension_is_additive(market):
    base, ext = FeatureEngine(), FeatureEngine(small_config().features)
    book = OrderBook()
    book.load(market.baselines[0].snapshot.bids, market.baselines[0].snapshot.asks)
    for i, d in enumerate(market.depths[:200]):
        book.apply(d.bids, d.asks)
        for e in (base, ext):
            e.on_trade(d.event_time_ms, book.best_ask[0], 1.0, i % 2 == 0)
            assert e.on_order_book(d.event_time_ms, book)
        a = base.snapshot(d.event_time_ms).features
        b = ext.snapshot(d.event_time_ms).features
        assert {k: b[k] for k in a} == a
    assert len(b) > len(a)
    assert FeatureConfig().extended is None


def test_feature_schema_is_complete_ordered_and_masked(market):
    cfg = small_config()
    specs = feature_specs(cfg.features)
    names = [s.name for s in specs]
    assert len(names) == len(set(names)) and not set(names) & set(EXCLUDED)
    cols = column_names(specs)
    assert cols[: len(names)] == names
    assert cols[len(names):] == [f"{s.name}__valid" for s in specs if s.missing == MASK]
    _, out = replay(market)
    warm = [o for o in out.observations if o.warm]
    for j, s in enumerate(specs):
        if s.missing != MASK:
            assert not any(math.isnan(o.values[j]) for o in warm), s.name
