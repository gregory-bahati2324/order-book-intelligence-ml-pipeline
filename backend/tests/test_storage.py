import json

import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.exchanges.binance.models import AggTrade, DepthEvent
from app.storage.manager import StorageManager
from app.storage.reader import SchemaMismatchError, list_files, read_stream
from app.storage.schemas import DEPTH_SCHEMA, STREAMS, depth_row, trade_row
from app.storage.writer import DiskGuard, ParquetStreamWriter, partition_dir, recover
from tests.helpers import T0_MS, wait_for

HOUR_MS = 3_600_000


def drow(uid: int, event_ms: int = T0_MS, bids=((100.0, 1.0),), asks=((101.0, 2.0),), raw=None):
    ev = DepthEvent(
        "BTCUSDT", event_ms, event_ms - 1, uid, uid, uid - 1, tuple(bids), tuple(asks), 5
    )
    return depth_row(ev, "binance_usdm", raw)


def test_partition_dir_layout(tmp_path):
    d = partition_dir(tmp_path, "depth", "BTCUSDT", T0_MS)
    assert d.relative_to(tmp_path).as_posix() == "depth/symbol=BTCUSDT/date=2023-11-14/hour=22"


def test_writer_roundtrip_preserves_values(tmp_path):
    w = ParquetStreamWriter(tmp_path, "depth")
    assert w.add(drow(1, raw='{"x":1}'))
    assert w.add(drow(2, bids=[(99.5, 0.0), (99.0, 3.25)], asks=[]))
    files = w.flush()
    assert len(files) == 1 and files[0].suffix == ".parquet"
    assert not list(tmp_path.rglob("*.tmp"))
    df = read_stream(tmp_path, "depth", "BTCUSDT")
    assert df.height == 2
    first, second = df.row(0, named=True), df.row(1, named=True)
    assert first["bids"] == [{"price": 100.0, "qty": 1.0}] and first["raw"] == '{"x":1}'
    assert second["bids"][0] == {"price": 99.5, "qty": 0.0} and second["asks"] == []
    assert first["recv_time_ns"] == 5 and first["exchange"] == "binance_usdm"
    assert w.rows_written == 2 and w.files_written == 1 and w.bytes_written > 0


def test_rows_split_across_hour_partitions(tmp_path):
    w = ParquetStreamWriter(tmp_path, "depth")
    w.add(drow(1, T0_MS))
    w.add(drow(2, T0_MS + HOUR_MS))
    files = w.flush()
    assert len(files) == 2
    assert {f.parent.name for f in files} == {"hour=22", "hour=23"}


def test_invalid_rows_are_rejected_and_counted_not_written(tmp_path):
    w = ParquetStreamWriter(tmp_path, "depth")
    bad_missing = drow(1)
    del bad_missing["symbol"]
    bad_type = drow(2)
    bad_type["final_update_id"] = "abc"
    assert not w.add(bad_missing)  # caught at add(): required field missing
    assert w.add(bad_type)  # passes the cheap check, caught at flush by the schema
    assert w.add(drow(3))
    w.flush()
    assert w.rows_rejected == 2
    df = read_stream(tmp_path, "depth", "BTCUSDT")
    assert df["final_update_id"].to_list() == [3]


def test_trade_stream_stores_aggressor(tmp_path):
    w = ParquetStreamWriter(tmp_path, "trades")
    t_sell = AggTrade("BTCUSDT", 5, 100.0, 0.5, T0_MS, T0_MS + 1, True)
    t_buy = AggTrade("BTCUSDT", 6, 100.5, 0.2, T0_MS, T0_MS + 1, False)
    w.add(trade_row(t_sell, "x"))
    w.add(trade_row(t_buy, "x"))
    w.flush()
    df = read_stream(tmp_path, "trades", "BTCUSDT")
    assert df["aggressor"].to_list() == ["sell", "buy"]
    assert df["buyer_is_maker"].to_list() == [True, False]


def test_reader_dedups_sorts_and_filters_by_time(tmp_path):
    w = ParquetStreamWriter(tmp_path, "depth")
    for uid in (3, 1, 2):
        w.add(drow(uid, T0_MS + uid * 1000))
    w.flush()
    for uid in (2, 3, 4):  # overlap after a restart: 2 and 3 duplicated
        w.add(drow(uid, T0_MS + uid * 1000))
    w.flush()
    df = read_stream(tmp_path, "depth", "BTCUSDT")
    assert df["final_update_id"].to_list() == [1, 2, 3, 4]
    sub = read_stream(tmp_path, "depth", "BTCUSDT", T0_MS + 2000, T0_MS + 4000)
    assert sub["final_update_id"].to_list() == [2, 3]


def test_reader_file_selection_by_hour_and_missing_data(tmp_path):
    w = ParquetStreamWriter(tmp_path, "depth")
    w.add(drow(1, T0_MS))
    w.add(drow(2, T0_MS + 2 * HOUR_MS))
    w.flush()
    assert len(list_files(tmp_path, "depth", "BTCUSDT")) == 2
    assert len(list_files(tmp_path, "depth", "BTCUSDT", start_ms=T0_MS + HOUR_MS)) == 1
    assert list_files(tmp_path, "depth", "ETHUSDT") == []
    empty = read_stream(tmp_path, "depth", "ETHUSDT")
    assert empty.height == 0 and "final_update_id" in empty.columns


def test_reader_detects_schema_mismatch(tmp_path):
    d = partition_dir(tmp_path, "depth", "BTCUSDT", T0_MS)
    d.mkdir(parents=True)
    pq.write_table(pa.table({"final_update_id": [1]}), d / "part-bad.parquet")
    with pytest.raises(SchemaMismatchError):
        read_stream(tmp_path, "depth", "BTCUSDT")


def test_recovery_removes_tmp_and_quarantines_corrupt_files(tmp_path):
    w = ParquetStreamWriter(tmp_path, "depth")
    w.add(drow(1))
    good = w.flush()[0]
    (good.parent / "part-crash.parquet.tmp").write_bytes(b"half written")
    corrupt = good.parent / "part-corrupt.parquet"
    corrupt.write_bytes(b"this is not parquet")
    report = recover(tmp_path)
    assert report.tmp_removed == 1 and report.corrupt_quarantined == 1 and report.files_ok == 1
    assert not corrupt.exists() and good.exists()
    assert not list(tmp_path.rglob("*.tmp"))  # the half-written file is really gone
    assert (tmp_path / "_quarantine" / corrupt.relative_to(tmp_path)).exists()
    assert (tmp_path / "_quarantine").exists()
    assert read_stream(tmp_path, "depth", "BTCUSDT").height == 1  # quarantine ignored
    assert recover(tmp_path / "does-not-exist").files_ok == 0


def test_disk_guard_limits(tmp_path):
    (tmp_path / "f.bin").write_bytes(b"x" * 2000)
    assert DiskGuard(tmp_path, max_bytes=10_000, refresh_s=0).check(force=True) == "ok"
    assert (
        DiskGuard(tmp_path, max_bytes=1000, refresh_s=0).check(force=True) == "max_bytes_exceeded"
    )
    assert DiskGuard(tmp_path, min_free_bytes=10**18).check(force=True) == "low_free_space"


def test_all_stream_specs_have_matching_schema_columns():
    for spec in STREAMS.values():
        assert spec.sort_key in spec.schema.names
        if spec.dedup_key:
            assert spec.dedup_key in spec.schema.names
    assert DEPTH_SCHEMA.field("raw").nullable


# ------------------------------------------------------------------ manager


async def test_manager_end_to_end_flush_on_stop(tmp_path):
    m = StorageManager(tmp_path, flush_rows=10_000, flush_interval_s=60)
    await m.start()
    for uid in range(1, 1001):
        assert m.submit("depth", drow(uid, T0_MS + uid))
    await m.stop()
    df = read_stream(tmp_path, "depth", "BTCUSDT")
    assert df.height == 1000
    assert m.stats()["rows_written"]["depth"] == 1000
    assert m.stats()["queue_size"] == 0


async def test_manager_row_count_triggers_size_rotation(tmp_path):
    m = StorageManager(tmp_path, flush_rows=100, flush_interval_s=60)
    await m.start()
    for uid in range(1, 351):
        m.submit("depth", drow(uid, T0_MS + uid))
        if uid % 50 == 0:
            await wait_for(lambda: m.stats()["queue_size"] == 0)
    await m.stop()
    assert len(list_files(tmp_path, "depth", "BTCUSDT")) >= 3
    assert read_stream(tmp_path, "depth", "BTCUSDT").height == 350


async def test_manager_queue_overflow_is_counted_and_logged_as_gap(tmp_path):
    m = StorageManager(tmp_path, queue_max=3, flush_interval_s=60)
    results = [m.submit("depth", drow(i, T0_MS + i)) for i in range(1, 11)]
    assert results.count(True) == 3 and results.count(False) == 7
    assert m.stats()["dropped_queue_full"] == {"depth": 7}
    await m.start()
    await m.stop()
    gaps = [
        json.loads(line) for line in (tmp_path / "_meta" / "gaps.jsonl").read_text().splitlines()
    ]
    assert gaps[0]["lost_rows"] == {"depth": 7}
    assert read_stream(tmp_path, "depth", "BTCUSDT").height == 3  # the accepted ones survive


async def test_manager_disk_guard_stops_writing_and_records_gap(tmp_path):
    m = StorageManager(tmp_path, flush_rows=1, flush_interval_s=60, max_bytes=1, disk_check_s=0)
    await m.start()
    m.submit("depth", drow(1, T0_MS))
    await wait_for(lambda: m.stats()["rows_written"]["depth"] == 1)
    m.submit("depth", drow(2, T0_MS + 1))
    await wait_for(lambda: m.stats()["discarded_disk"].get("depth", 0) == 1)
    assert m.stats()["disk_status"] == "max_bytes_exceeded"
    await m.stop()
    assert read_stream(tmp_path, "depth", "BTCUSDT").height == 1
    gap = json.loads((tmp_path / "_meta" / "gaps.jsonl").read_text().splitlines()[0])
    assert gap["lost_rows"]["depth:disk"] == 1


async def test_manager_survives_restart_and_duplicate_overlap(tmp_path):
    m1 = StorageManager(tmp_path, flush_interval_s=60)
    await m1.start()
    for uid in range(1, 6):
        m1.submit("depth", drow(uid, T0_MS + uid))
    await m1.stop()
    (next(tmp_path.rglob("*.parquet")).parent / "part-x.parquet.tmp").write_bytes(b"junk")
    m2 = StorageManager(tmp_path, flush_interval_s=60)
    rep = await m2.start()
    assert rep.tmp_removed == 1
    assert not list(tmp_path.rglob("*.tmp"))
    for uid in range(4, 9):  # overlaps 4,5
        m2.submit("depth", drow(uid, T0_MS + uid))
    await m2.stop()
    df = read_stream(tmp_path, "depth", "BTCUSDT")
    assert df["final_update_id"].to_list() == list(range(1, 9))
    assert isinstance(df, pl.DataFrame)


async def test_manager_survives_rows_for_an_unknown_stream(tmp_path):
    m = StorageManager(tmp_path, flush_interval_s=60)
    await m.start()
    m.submit("not_a_stream", {"x": 1})  # a programming error must not kill the writer task
    m.submit("depth", drow(1, T0_MS))
    await m.stop()
    assert m.stats()["unknown_stream_rows"] == {"not_a_stream": 1}
    assert read_stream(tmp_path, "depth", "BTCUSDT").height == 1
