"""Trade persistence under failure: partial flushes, shutdown, overflow, partitioning."""

import json

import pyarrow.parquet as pq

import app.storage.writer as writer_mod
from app.exchanges.binance.models import AggTrade
from app.ml.store import exclusions_from_gaps, read_gap_records
from app.storage.manager import StorageManager
from app.storage.reader import read_stream
from app.storage.schemas import trade_row
from app.storage.writer import ParquetStreamWriter

HOUR = 3_600_000
BASE = 1_700_000_000_000 - 1_700_000_000_000 % HOUR


def trade(i, trade_ms, event_ms=None, buyer_is_maker=False):
    ev = trade_ms if event_ms is None else event_ms
    return AggTrade("BTCUSDT", i, 100.0 + i, 0.5, trade_ms, ev, buyer_is_maker, ev * 1_000_000)


def rows_on_disk(root):
    return sum(pq.read_metadata(f).num_rows for f in root.rglob("*.parquet"))


class FailNth:
    """pq.write_table that raises OSError on the listed call numbers."""

    def __init__(self, real, fail_on):
        self.real, self.fail_on, self.calls = real, set(fail_on), 0

    def __call__(self, *a, **k):
        self.calls += 1
        if self.calls in self.fail_on:
            raise OSError("disk full")
        return self.real(*a, **k)


def test_trade_partitions_roundtrip_across_hours_with_every_field(tmp_path):
    w = ParquetStreamWriter(tmp_path, "trades", 10**9)
    ts = [BASE + HOUR - 1, BASE + HOUR, BASE + 5]  # partitioned by TRADE time (hour edge)
    for i, t in enumerate(ts, start=1):
        assert w.add(trade_row(trade(i, t, event_ms=t + 3, buyer_is_maker=bool(i % 2)), "x"))
    w.add(trade_row(trade(2, ts[1]), "x"))  # duplicate id (restart overlap)
    w.flush()
    assert len({f.parent for f in tmp_path.rglob("*.parquet")}) == 2
    df = read_stream(tmp_path, "trades", "BTCUSDT")
    assert df["trade_id"].to_list() == [1, 2, 3]  # sorted and de-duplicated
    row = df.row(0, named=True)
    assert row["trade_time_ms"] == ts[0] and row["event_time_ms"] == ts[0] + 3
    assert row["buyer_is_maker"] is True and row["aggressor"] == "sell"
    assert row["price"] == 101.0 and row["quantity"] == 0.5 and row["exchange"] == "x"


def test_partial_flush_failure_never_duplicates_rows_on_retry(tmp_path, monkeypatch):
    w = ParquetStreamWriter(tmp_path, "trades", 10**9)
    w.add(trade_row(trade(1, BASE + 10), "x"))
    w.add(trade_row(trade(2, BASE + HOUR + 10), "x"))  # a second partition
    monkeypatch.setattr(writer_mod.pq, "write_table", FailNth(pq.write_table, {2}))
    try:
        w.flush()
        raise AssertionError("expected the injected disk error")
    except OSError:
        pass
    assert w.pending_rows == 1  # exactly the unwritten partition is still buffered
    w.flush()
    assert w.pending_rows == 0 and rows_on_disk(tmp_path) == 2 and w.rows_written == 2
    assert sorted(read_stream(tmp_path, "trades", "BTCUSDT")["trade_id"].to_list()) == [1, 2]


async def test_shutdown_flushes_everything_that_was_queued(tmp_path):
    m = StorageManager(tmp_path, flush_interval_s=3600, flush_rows=10**9, min_free_bytes=0)
    await m.start()
    for i in range(1, 501):
        assert m.submit("trades", trade_row(trade(i, BASE + i), "x"))
    await m.stop()  # nothing has been flushed yet: stop() must drain and flush it all
    assert m.stats()["queue_size"] == 0 and m.stats()["rows_written"]["trades"] == 500
    assert read_stream(tmp_path, "trades", "BTCUSDT").height == 500
    assert not list(tmp_path.rglob("*.tmp"))


async def test_transient_disk_error_at_shutdown_is_retried_without_loss(tmp_path, monkeypatch):
    m = StorageManager(tmp_path, flush_interval_s=3600, min_free_bytes=0)
    await m.start()
    for i in range(1, 6):
        m.submit("trades", trade_row(trade(i, BASE + i), "x"))
    monkeypatch.setattr(writer_mod.pq, "write_table", FailNth(pq.write_table, {1}))
    await m.stop()
    assert m.stats()["rows_written"]["trades"] == 5 and m.stats()["flush_failures"] >= 1
    assert rows_on_disk(tmp_path) == 5 and not m.lost_on_shutdown


async def test_persistent_disk_error_at_shutdown_is_counted_and_recorded_as_a_gap(
    tmp_path, monkeypatch
):
    m = StorageManager(tmp_path, flush_interval_s=3600, min_free_bytes=0)
    await m.start()
    for i in range(1, 6):
        m.submit("trades", trade_row(trade(i, BASE + i), "x"))
    monkeypatch.setattr(writer_mod.pq, "write_table", FailNth(pq.write_table, set(range(1, 99))))
    await m.stop()  # must neither raise nor hang
    s = m.stats()
    assert s["lost_on_shutdown"] == {"trades": 5} and s["rows_written"]["trades"] == 0
    (gap,) = read_gap_records(tmp_path)
    assert gap["lost_rows"] == {"trades:shutdown": 5}
    # replay turns that record into an exclusion window, so the lost trades cannot go unnoticed
    (excl,) = exclusions_from_gaps([gap], pad_ms=0)
    assert excl.reason == "storage_loss_trades"


async def test_queue_overflow_drops_are_counted_per_stream_and_excluded_from_replay(tmp_path):
    m = StorageManager(tmp_path, queue_max=3, flush_interval_s=3600, min_free_bytes=0)
    results = [m.submit("trades", trade_row(trade(i, BASE + i), "x")) for i in range(1, 8)]
    assert results == [True] * 3 + [False] * 4
    await m.start()
    await m.stop()
    s = m.stats()
    assert s["submitted"]["trades"] == 3 and s["dropped_queue_full"]["trades"] == 4
    assert s["rows_written"]["trades"] == 3  # dropped + written == offered: nothing unaccounted
    (gap,) = read_gap_records(tmp_path)
    assert gap["lost_rows"] == {"trades": 4}
    assert exclusions_from_gaps([gap], 0)[0].reason == "storage_loss_trades"


async def test_one_bad_row_never_kills_the_writer_task(tmp_path, monkeypatch):
    m = StorageManager(tmp_path, flush_interval_s=0.05, min_free_bytes=0)
    real_add = m._writers["trades"].add

    def add(row):
        if row["trade_id"] == 2:
            raise RuntimeError("unexpected writer bug")
        return real_add(row)

    monkeypatch.setattr(m._writers["trades"], "add", add)
    await m.start()
    for i in (1, 2, 3):
        m.submit("trades", trade_row(trade(i, BASE + i), "x"))
    await m.stop()  # would raise if the task had died
    assert m.stats()["ingest_errors"] == {"trades": 1}
    assert read_stream(tmp_path, "trades", "BTCUSDT")["trade_id"].to_list() == [1, 3]


def test_gap_file_is_valid_jsonl(tmp_path):
    (tmp_path / "_meta").mkdir()
    (tmp_path / "_meta" / "gaps.jsonl").write_text(json.dumps({"lost_rows": {"trades": 1}}) + "\n")
    assert read_gap_records(tmp_path) == [{"lost_rows": {"trades": 1}}]
