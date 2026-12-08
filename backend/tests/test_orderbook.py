import random

import orjson
import pytest

from app.exchanges.binance.models import AggTrade, DepthEvent, DepthSnapshot, Side
from app.exchanges.binance.parser import (
    ParseError,
    parse_agg_trade,
    parse_depth_event,
    parse_snapshot,
    parse_stream_message,
)
from app.orderbook.engine import OrderBook
from app.orderbook.synchronizer import Action, OrderBookSynchronizer, SyncState


def ev(U, u, pu, bids=(), asks=()):
    return DepthEvent("BTCUSDT", 0, 0, U, u, pu, tuple(bids), tuple(asks))


def snap(last_id, bids=((100.0, 1.0),), asks=((101.0, 1.0),)):
    return DepthSnapshot("BTCUSDT", last_id, 0, 0, tuple(bids), tuple(asks))


# ------------------------------------------------------------------- engine


def test_engine_best_prices_mid_spread():
    b = OrderBook()
    b.load([(100.0, 2.0), (99.5, 1.0)], [(100.5, 3.0), (101.0, 1.0)])
    assert b.best_bid == (100.0, 2.0)
    assert b.best_ask == (100.5, 3.0)
    assert b.mid_price == pytest.approx(100.25)
    assert b.spread == pytest.approx(0.5)
    assert not b.is_crossed


def test_engine_update_and_delete_levels():
    b = OrderBook()
    b.load([(100.0, 2.0), (99.0, 1.0)], [(101.0, 3.0)])
    b.apply([(100.0, 5.0)], [])  # replace quantity (absolute, not delta)
    assert b.best_bid == (100.0, 5.0)
    b.apply([(100.0, 0.0)], [])  # delete best bid
    assert b.best_bid == (99.0, 1.0)
    b.apply([(98.0, 4.0)], [(101.0, 0.0)])
    assert b.best_ask is None
    assert b.top_bids(5) == [(99.0, 1.0), (98.0, 4.0)]


def test_engine_delete_nonexistent_level_is_noop():
    b = OrderBook()
    b.load([(100.0, 1.0)], [(101.0, 1.0)])
    b.apply([(50.0, 0.0)], [(200.0, 0.0)])
    assert b.n_bid_levels == 1 and b.n_ask_levels == 1


def test_engine_top_n_ordering_and_depth_volume():
    b = OrderBook()
    b.load([(p, 1.0) for p in (97.0, 100.0, 98.0, 99.0)], [(p, 2.0) for p in (104.0, 101.0, 103.0)])
    assert [p for p, _ in b.top_bids(3)] == [100.0, 99.0, 98.0]
    assert [p for p, _ in b.top_asks(2)] == [101.0, 103.0]
    assert b.depth_volume(2) == (2.0, 4.0)


def test_engine_empty_book():
    b = OrderBook()
    assert b.best_bid is None and b.best_ask is None
    assert b.mid_price is None and b.spread is None


# ------------------------------------------------------------------- parser

DEPTH = {
    "e": "depthUpdate",
    "E": 1700000000123,
    "T": 1700000000120,
    "s": "BTCUSDT",
    "U": 10,
    "u": 12,
    "pu": 9,
    "b": [["100.0", "1.5"], ["99.9", "0"]],
    "a": [["100.1", "2.0"]],
    "unexpected_new_field": "ignored",
}


def test_parse_depth_event():
    e = parse_depth_event(DEPTH, recv_time_ns=5)
    assert (e.first_update_id, e.final_update_id, e.prev_final_update_id) == (10, 12, 9)
    assert e.bids == ((100.0, 1.5), (99.9, 0.0))
    assert e.asks == ((100.1, 2.0),)
    assert e.recv_time_ns == 5


@pytest.mark.parametrize("missing", ["U", "u", "pu", "b", "a", "s", "E"])
def test_parse_depth_missing_field_raises(missing):
    bad = {k: v for k, v in DEPTH.items() if k != missing}
    with pytest.raises(ParseError):
        parse_depth_event(bad)


def test_parse_depth_rejects_bad_levels_and_ids():
    with pytest.raises(ParseError):
        parse_depth_event({**DEPTH, "b": [["abc", "1"]]})
    with pytest.raises(ParseError):
        parse_depth_event({**DEPTH, "b": [["-1", "1"]]})
    with pytest.raises(ParseError):
        parse_depth_event({**DEPTH, "U": 20, "u": 10})


def test_parse_agg_trade_and_aggressor_side():
    base = {
        "e": "aggTrade",
        "E": 2,
        "a": 77,
        "s": "BTCUSDT",
        "p": "100.5",
        "q": "0.25",
        "f": 1,
        "l": 1,
        "T": 1,
        "m": True,
    }
    t = parse_agg_trade(base)
    assert (t.trade_id, t.price, t.quantity) == (77, 100.5, 0.25)
    # buyer is maker -> a seller crossed the spread -> aggressive SELL
    assert t.aggressor is Side.SELL
    assert parse_agg_trade({**base, "m": False}).aggressor is Side.BUY


def test_parse_agg_trade_rejects_invalid():
    base = {"e": "aggTrade", "E": 2, "a": 1, "s": "X", "p": "0", "q": "1", "T": 1, "m": False}
    with pytest.raises(ParseError):
        parse_agg_trade(base)


def test_parse_snapshot():
    s = parse_snapshot({"lastUpdateId": 42, "bids": [["1", "2"]], "asks": [["3", "4"]]}, "BTCUSDT")
    assert s.last_update_id == 42 and s.bids == ((1.0, 2.0),)


def test_parse_stream_message_variants():
    combined = orjson.dumps({"stream": "btcusdt@depth@100ms", "data": DEPTH})
    assert isinstance(parse_stream_message(combined), DepthEvent)
    trade = {"e": "aggTrade", "E": 2, "a": 1, "s": "X", "p": "1", "q": "1", "T": 1, "m": False}
    assert isinstance(parse_stream_message(orjson.dumps(trade)), AggTrade)
    assert parse_stream_message(orjson.dumps({"result": None, "id": 1})) is None
    with pytest.raises(ParseError):
        parse_stream_message(b"not json")
    with pytest.raises(ParseError):
        parse_stream_message(b"[1,2,3]")


# ------------------------------------------------------------- synchronizer


def test_not_published_until_synced():
    s = OrderBookSynchronizer("BTCUSDT")
    assert s.synced_book() is None
    assert s.start() is Action.NEED_SNAPSHOT
    assert s.synced_book() is None


def test_events_ignored_while_disconnected():
    s = OrderBookSynchronizer("BTCUSDT")
    assert s.on_event(ev(1, 2, 0)) is Action.NONE


def test_valid_bridge_with_buffered_events():
    s = OrderBookSynchronizer("BTCUSDT")
    s.start()
    s.on_event(ev(90, 95, 89, bids=[(100.0, 9.0)]))  # u < L, dropped
    s.on_event(ev(96, 105, 95, bids=[(100.0, 2.0)]))  # U <= L=100 <= u, bridging
    s.on_event(ev(106, 110, 105, asks=[(101.0, 5.0)]))
    assert s.on_snapshot(snap(100)) is Action.SYNCED
    book = s.synced_book()
    assert book is not None
    assert book.best_bid == (100.0, 2.0)  # bridging event applied over snapshot
    assert book.best_ask == (101.0, 5.0)
    assert s.last_update_id == 110


def test_snapshot_before_events_waits_then_bridges():
    s = OrderBookSynchronizer("BTCUSDT")
    s.start()
    assert s.on_snapshot(snap(100)) is Action.NONE
    assert s.state is SyncState.SYNCING
    assert s.synced_book() is None
    assert s.on_event(ev(50, 99, 49)) is Action.NONE  # u < L, dropped, still waiting
    assert s.on_event(ev(100, 102, 99, bids=[(100.0, 7.0)])) is Action.SYNCED
    assert s.synced_book().best_bid == (100.0, 7.0)


def test_exact_boundary_cases_of_bridge():
    # u == L is allowed (U <= L <= u)
    s = OrderBookSynchronizer("BTCUSDT")
    s.start()
    s.on_event(ev(95, 100, 94))
    assert s.on_snapshot(snap(100)) is Action.SYNCED
    # U == L is allowed
    s = OrderBookSynchronizer("BTCUSDT")
    s.start()
    s.on_event(ev(100, 103, 99))
    assert s.on_snapshot(snap(100)) is Action.SYNCED


def test_stale_snapshot_triggers_refetch_and_keeps_buffer():
    s = OrderBookSynchronizer("BTCUSDT")
    s.start()
    s.on_event(ev(200, 210, 199))  # first buffered U=200 > L=100
    assert s.on_snapshot(snap(100)) is Action.NEED_SNAPSHOT
    assert s.state is SyncState.BUFFERING and s.needs_snapshot
    assert s.synced_book() is None
    assert "too old" in s.last_invalid_reason
    assert s.resync_count == 0  # not a continuity loss
    # a newer snapshot bridges to the *retained* buffer
    s.on_event(ev(211, 220, 210))
    assert s.on_snapshot(snap(205)) is Action.SYNCED
    assert s.last_update_id == 220


def test_gap_inside_buffer_during_bridge_invalidates():
    s = OrderBookSynchronizer("BTCUSDT")
    s.start()
    s.on_event(ev(96, 105, 95))
    s.on_event(ev(110, 120, 109))  # pu != 105 -> gap
    assert s.on_snapshot(snap(100)) is Action.NEED_SNAPSHOT
    assert s.state is SyncState.INVALID
    assert "gap" in s.last_invalid_reason


def test_gap_after_sync_invalidates_and_stops_publishing():
    s = OrderBookSynchronizer("BTCUSDT")
    s.start()
    s.on_event(ev(96, 105, 95))
    s.on_snapshot(snap(100))
    assert s.on_event(ev(106, 110, 105)) is Action.APPLIED
    assert s.synced_book() is not None
    assert s.on_event(ev(120, 125, 119)) is Action.NEED_SNAPSHOT  # gap
    assert s.state is SyncState.INVALID
    assert s.synced_book() is None
    assert s.resync_count == 1


def test_resync_after_gap_recovers_with_new_snapshot():
    s = OrderBookSynchronizer("BTCUSDT")
    s.start()
    s.on_event(ev(96, 105, 95))
    s.on_snapshot(snap(100))
    s.on_event(ev(120, 125, 119))  # gap; offending event buffered
    s.on_event(ev(126, 130, 125, bids=[(100.0, 3.0)]))
    assert s.on_snapshot(snap(124, bids=[(100.0, 1.0)])) is Action.SYNCED
    assert s.synced_book().best_bid == (100.0, 3.0)
    assert s.last_update_id == 130


def test_duplicate_event_after_sync_is_ignored():
    s = OrderBookSynchronizer("BTCUSDT")
    s.start()
    s.on_event(ev(96, 105, 95))
    s.on_snapshot(snap(100))
    s.on_event(ev(106, 110, 105, bids=[(100.0, 4.0)]))
    assert s.on_event(ev(106, 110, 105, bids=[(100.0, 99.0)])) is Action.NONE
    assert s.state is SyncState.SYNCED
    assert s.synced_book().best_bid == (100.0, 4.0)


def test_late_snapshot_when_synced_is_ignored():
    s = OrderBookSynchronizer("BTCUSDT")
    s.start()
    s.on_event(ev(96, 105, 95))
    s.on_snapshot(snap(100))
    assert s.on_snapshot(snap(500)) is Action.NONE
    assert s.last_update_id == 105


def test_buffer_overflow_forces_restart_instead_of_dropping_silently():
    s = OrderBookSynchronizer("BTCUSDT", max_buffer=3)
    s.start()
    for i in range(4):
        s.on_event(ev(10 * i + 1, 10 * i + 10, 10 * i))
    assert s.state is SyncState.INVALID
    assert s.resync_count == 1


def test_disconnect_then_restart_resets_everything():
    s = OrderBookSynchronizer("BTCUSDT")
    s.start()
    s.on_event(ev(96, 105, 95))
    s.on_snapshot(snap(100))
    s.disconnect()
    assert s.state is SyncState.DISCONNECTED and s.synced_book() is None
    s.start()
    assert s.last_update_id is None and s.state is SyncState.BUFFERING


def test_randomized_stream_matches_reference_book_with_gaps():
    """Generate a consistent stream, inject gaps, and check that whenever the
    synchronizer reports SYNCED its book equals an independently maintained reference."""
    rng = random.Random(1234)
    truth = OrderBook()
    truth.load([(100.0 - i, 1.0) for i in range(20)], [(101.0 + i, 1.0) for i in range(20)])
    uid = 1000
    log: list[tuple[DepthEvent, tuple]] = []  # (event, truth state after applying it)

    def state(b):
        return (b.top_bids(50), b.top_asks(50))

    snapshots: dict[int, DepthSnapshot] = {}
    prev_u = uid
    for _ in range(400):
        first = prev_u + 1
        last = first + rng.randint(0, 3)
        bids = [(100.0 - rng.randint(0, 25), float(rng.choice([0, 0, 1, 2, 5]))) for _ in range(3)]
        asks = [(101.0 + rng.randint(0, 25), float(rng.choice([0, 0, 1, 2, 5]))) for _ in range(3)]
        truth.apply(bids, asks)
        e = ev(first, last, prev_u, bids, asks)
        log.append((e, state(truth)))
        snapshots[last] = DepthSnapshot(
            "BTCUSDT", last, 0, 0, tuple(truth.top_bids(1000)), tuple(truth.top_asks(1000))
        )
        prev_u = last

    s = OrderBookSynchronizer("BTCUSDT")
    s.start()
    # Take a snapshot from the middle of the stream while events 0..N already buffered.
    snap_idx = 150
    for e, _ in log[: snap_idx + 5]:
        s.on_event(e)
    assert s.on_snapshot(snapshots[log[snap_idx][0].final_update_id]) is Action.SYNCED
    assert state(s.synced_book()) == log[snap_idx + 4][1]

    checked = 0
    for i in range(snap_idx + 5, len(log)):
        if i == 300:
            continue  # inject a dropped event -> gap on the next one
        action = s.on_event(log[i][0])
        if i < 300:
            assert action is Action.APPLIED
            assert state(s.synced_book()) == log[i][1]
            checked += 1
        elif i == 301:
            assert action is Action.NEED_SNAPSHOT
            assert s.synced_book() is None
            break
    assert checked > 100
