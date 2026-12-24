import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.analytics.order_flow import TopOfBook, ofi_increment
from app.exchanges.binance.models import DepthEvent, DepthSnapshot
from app.orderbook.engine import OrderBook
from app.storage.schemas import STREAMS
from app.strategy_lab.core import (
    MLOFI,
    MS,
    Backtest,
    Config,
    Trigger,
    equity_curves,
    replay,
    splits,
    walk,
)
from app.strategy_lab.coverage import coverage
from app.strategy_lab.events import EventConfig, EventStrategies
from app.strategy_lab.live import LiveSession


def _run(fee):
    bt = Backtest(Config(qty=1, fee_rate=fee, horizons_s=(1,), persist_ms=0))
    bt.snapshot(0, DepthSnapshot("BTCUSDT", 1, 0, 0, ((100, 9),), ((101, 1),)))

    def depth(ms, u, bids=(), asks=()):
        bt.depth(ms * MS, DepthEvent("BTCUSDT", ms, ms, u, u, u - 1, bids, asks, ms * MS))

    depth(10, 1)  # bridge; OBI = 0.8 => LONG
    depth(200, 2)  # entry at ask 101
    depth(1400, 3, bids=((100, 0), (103, 9)), asks=((101, 0), (104, 1)))  # exit at bid
    return bt, depth


def test_long_fill_fees_and_latency():
    bt, _ = _run(0.001)
    (t,) = [t for t in bt.trades if t["strategy"] == "E001"]
    assert (t["entry_ns"], t["entry_price"], t["exit_price"]) == (200 * MS, 101, 103)
    assert t["net"] == pytest.approx(2 - 0.204)


def test_no_fee_means_no_net():
    bt, _ = _run(None)
    assert bt.trades[0]["net"] is None


def test_gap_resets_state():
    bt, depth = _run(None)
    depth(1500, 9)
    assert bt.stats["depth_gaps"] == 1 and not bt.slots


def test_trigger_and_walk():
    t = Trigger(0.5, 100, 0.5)
    assert [t.update(ms, v) for ms, v in ((0, 0.6), (100, 0.7), (200, 0.8))] == [0, 1, 0]
    assert walk([(10, 1), (11, 1)], 3) == (2, 10.5)


def test_mlofi_branches_and_missing_rank():
    cfg = Config(mlofi_levels=1, mlofi_min_agree=1)
    m = MLOFI(cfg)
    m.update(0, [(100, 5)], [(101, 5)])
    _, f = m.update(1, [(100.5, 2)], [(101, 3)])  # bid up +2, ask shrinks +2
    prev, cur = TopOfBook(100, 5, 101, 5), TopOfBook(100.5, 2, 101, 3)
    assert f["mlofi"] == [ofi_increment(prev, cur)] == [4]
    assert m.update(2, [], [(101, 3)])[0] is None


def test_replay_and_coverage_on_stored_files(tmp_path):
    def write(stream, rows):
        d = tmp_path / stream / "symbol=BTCUSDT" / "date=1970-01-01" / "hour=00"
        d.mkdir(parents=True)
        pq.write_table(pa.Table.from_pylist(rows, schema=STREAMS[stream].schema), d / "a.parquet")

    base = {"exchange": "binance", "symbol": "BTCUSDT"}
    side = [{"price": 100.0, "qty": 9.0}]
    ask = [{"price": 101.0, "qty": 1.0}]
    write("baselines", [{**base, "recv_time_ns": MS, "last_update_id": 1,
                         "bids": side, "asks": ask}])
    write("depth", [{**base, "event_time_ms": t, "transaction_time_ms": t,
                     "recv_time_ns": t * MS, "first_update_id": u, "final_update_id": u,
                     "prev_final_update_id": u - 1, "bids": [], "asks": [], "raw": None}
                    for t, u in ((10, 1), (500, 2), (900, 5))])
    result = replay(tmp_path, Config())
    assert result["stats"]["depth_gaps"] == 1 and result["signals"]
    report = coverage(tmp_path)
    assert report["depth"]["sequence_gaps"] == 1 and not report["usable"]["E005-E009"]


def _book(best_ask=101, best_bid=100, bid_qty=1, asks=None):
    book = OrderBook()
    bids = [(best_bid, bid_qty)] + [(best_bid - i, 1) for i in range(1, 6)]
    book.load(bids, asks or [(best_ask + i, 1) for i in range(6)])
    return book


def _swept():
    ev = EventStrategies(EventConfig(baseline_windows=1))
    ev.on_book(0, _book())
    ev.on_trade(500, 101, 1, True)
    ev.on_book(1000, _book())
    for price in (101, 102, 103):
        ev.on_trade(1900, price, 1, True)
    assert ev.on_book(2000, _book(104, 103)) == []  # candidate only, no entry yet
    return ev


def test_sweep_continuation_needs_later_buying():
    ev = _swept()
    ev.on_trade(2100, 104, 1, True)
    assert [e[:2] for e in ev.on_book(2300, _book(105, 104))] == [("E007", 1)]


def test_sweep_reversal_needs_selling_and_refill():
    ev = _swept()
    ev.on_trade(2100, 103, 2, False)
    assert [e[:2] for e in ev.on_book(2300, _book())] == [("E008", -1)]


def test_wall_entry_only_after_hit_and_bounce():
    ev = EventStrategies(EventConfig(wall_age_ms=100, wall_distance_bps=100))
    wall = _book(bid_qty=10)
    assert not ev.on_book(0, wall) and not ev.on_book(200, wall)
    ev.on_trade(300, 100, 1, False)
    assert not ev.on_book(400, _book(bid_qty=9))
    assert not ev.on_book(500, _book(bid_qty=9))  # no bounce yet
    out = ev.on_book(600, _book(best_ask=101.6, bid_qty=9))
    assert [e[:2] for e in out] == [("E009", 1)]


def test_splits_purge_boundary_trades_and_equity_accumulates():
    def trade(signal, exit_):
        return {"strategy": "E001", "horizon_s": 1, "signal_ns": signal, "exit_ns": exit_,
                "gross": 1.0, "net": 1.0}

    trades = [trade(10, 20), trade(55, 65), trade(90, 95)]
    out = splits(trades, 0, 100, (1,), "net")
    assert [out[k][0]["trades"] for k in ("development", "validation", "test")] == [1, 0, 1]
    assert [v for _, v in equity_curves(trades, "net")["E001_1s"]] == [1, 2, 3]


def test_forward_return_uses_later_book_only():
    bt, _ = _run(None)
    row = next(r for r in bt.results()["summary"] if r["strategy"] == "E001")
    signal = next(x for x in bt.signals if x["strategy"] == "E001")
    assert signal["forward_bps"][1] > 0 and row["direction_hit_rate"] == 1


def test_live_session_signals_and_resets_on_invalid_book():
    class Manager:
        book = _book(bid_qty=20)

        def synced_book(self):
            return self.book

    class Pipeline:
        manager = Manager()

    session = LiveSession(Pipeline(), ("E001",))
    for ms in (0, 400):
        session.on_event(DepthEvent("BTCUSDT", ms, ms, 1, 1, 0, (), (), (ms + 1) * MS))
    assert [(s["strategy"], s["side"]) for s in session.signals] == [("E001", 1)]
    assert not session.slots and session.error is None
    Manager.book = None
    session.on_event(None)
    assert session.started is None


def test_signal_carries_passed_conditions_and_indicator_samples():
    bt, _ = _run(None)
    signal = next(x for x in bt.signals if x["strategy"] == "E001")
    assert signal["conditions"][0]["passed"]
    assert "E001" in bt.prices[-1][3]
