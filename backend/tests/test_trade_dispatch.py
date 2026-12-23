"""aggTrade parsing in combined frames, dispatch to storage, and failure isolation."""

import pytest

from app.exchanges.binance.models import Side
from app.exchanges.binance.parser import ParseError, parse_agg_trade, parse_stream_message
from app.ingestion.pipeline import IngestionPipeline
from app.storage.manager import StorageManager
from tests.helpers import T0_MS, depth_frame, trade_frame


class _Storage(StorageManager):
    """Records submissions instead of writing (the hot path never touches disk)."""

    def __init__(self):
        super().__init__("unused-root")
        self.rows: list[tuple[str, dict]] = []

    def submit(self, stream, row):
        self.rows.append((stream, row))
        return True


def make_pipeline(**hooks):
    storage = _Storage()

    async def fetch():  # never called: these tests feed no snapshot
        raise RuntimeError

    return IngestionPipeline("binance_usdm", "BTCUSDT", storage, fetch, **hooks), storage


def test_agg_trade_parsing_maps_every_field_and_aggressor():
    raw = {"e": "aggTrade", "E": 1700000000123, "s": "BTCUSDT", "a": 77, "p": "43210.5",
           "q": "0.250", "f": 80, "l": 82, "T": 1700000000120, "m": True}
    t = parse_agg_trade(raw, recv_time_ns=5)
    assert (t.symbol, t.trade_id, t.price, t.quantity) == ("BTCUSDT", 77, 43210.5, 0.25)
    assert (t.trade_time_ms, t.event_time_ms, t.recv_time_ns) == (1700000000120, 1700000000123, 5)
    assert t.buyer_is_maker is True and t.aggressor is Side.SELL  # m=True: the seller hit the bid
    assert parse_agg_trade({**raw, "m": False}).aggressor is Side.BUY


@pytest.mark.parametrize("patch", [{"p": "0"}, {"q": "-1"}, {"p": "abc"}, {"a": None}, {"e": "x"}])
def test_malformed_agg_trades_are_rejected_never_partially_parsed(patch):
    raw = {"e": "aggTrade", "E": 1, "s": "BTCUSDT", "a": 1, "p": "1", "q": "1", "T": 1, "m": True}
    with pytest.raises(ParseError):
        parse_agg_trade({**raw, **patch})


def test_missing_required_field_is_a_parse_error():
    with pytest.raises(ParseError):
        parse_agg_trade({"e": "aggTrade", "E": 1, "s": "BTCUSDT", "a": 1, "p": "1", "q": "1"})


def test_combined_stream_frames_and_bare_events_both_parse():
    wrapped = trade_frame(5, 100.0, 0.5, False, T0_MS)
    assert parse_stream_message(wrapped).trade_id == 5
    import orjson

    bare = orjson.dumps(orjson.loads(wrapped)["data"])
    assert parse_stream_message(bare).trade_id == 5
    assert parse_stream_message(b'{"result":null,"id":1}') is None  # subscription ack


async def test_interleaved_depth_and_trades_are_dispatched_to_their_streams():
    pipe, storage = make_pipeline()
    pipe.on_message(trade_frame(1, 100.0, 0.5, True, T0_MS), 1)
    pipe.on_message(depth_frame(1, 2, 0, [(99.0, 1.0)], [(101.0, 1.0)], T0_MS + 1), 2)
    pipe.on_message(trade_frame(2, 101.0, 0.2, False, T0_MS + 2), 3)
    pipe.on_message(b'{"result":null,"id":1}', 4)
    assert [s for s, _ in storage.rows] == ["trades", "depth", "trades"]
    first, _, last = (r for _, r in storage.rows)
    assert (first["trade_id"], first["aggressor"], first["recv_time_ns"]) == (1, "sell", 1)
    assert (last["trade_id"], last["aggressor"]) == (2, "buy")
    m = pipe.metrics()
    assert (m["trades"], m["depth_events"], m["ignored_frames"], m["parse_errors"]) == (2, 1, 1, 0)


async def test_hook_failures_do_not_escape_the_websocket_path_or_lose_the_trade():
    def boom(*_):
        raise ValueError("analytics bug")

    pipe, storage = make_pipeline(on_trade=boom, on_state_change=boom, on_book_applied=boom)
    pipe.on_message(trade_frame(1, 100.0, 0.5, True, T0_MS), 1)  # must not raise
    pipe.on_message(trade_frame(2, 100.0, 0.5, False, T0_MS + 1), 2)
    assert [r["trade_id"] for s, r in storage.rows if s == "trades"] == [1, 2]
    assert pipe.metrics()["hook_errors"] == 2 and pipe.trades == 2
