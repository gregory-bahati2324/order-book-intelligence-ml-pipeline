"""End to end: captured Parquet -> replay -> labels -> dataset -> report, via the same
writers the live collector uses. Needs PyArrow and Polars."""

import json

import pytest

pytest.importorskip("pyarrow")
pytest.importorskip("polars")

import numpy as np
import pyarrow.parquet as pq

from app.ml import pipeline, store
from app.ml.cli import main
from app.ml.config import ConfigError, DatasetConfig, LabelConfig, load_configs
from app.ml.dataset import SequenceDataset, validate_dataset
from app.ml.inspect_data import quality_report, validate_raw
from app.storage.schemas import baseline_row, depth_row, trade_row
from app.storage.writer import ParquetStreamWriter
from tests.ml_helpers import Market, small_config

HOUR = 3_600_000
START = 1_700_000_000_000 - 1_700_000_000_000 % HOUR + HOUR - 90_000  # crosses an hour


def capture(root, market):
    writers = {s: ParquetStreamWriter(root, s, 10**9) for s in ("depth", "trades", "baselines")}
    for d in market.depths:
        assert writers["depth"].add(depth_row(d, "binance_usdm"))
    for t in market.trades:
        assert writers["trades"].add(trade_row(t, "binance_usdm"))
    for b in market.baselines:
        assert writers["baselines"].add(
            baseline_row(b.snapshot, "binance_usdm", b.recv_time_ns))
    for w in writers.values():
        w.flush()


@pytest.fixture()
def data(tmp_path):
    for i, symbol in enumerate(("BTCUSDT", "ETHUSDT")):
        capture(tmp_path / "raw", Market.run(2_400, seed=11 + i, symbol=symbol, start_ms=START))
    return tmp_path


LCFG = LabelConfig(horizons_ms=(1_000, 5_000), vol_lookback_ms=20_000)
DCFG = DatasetConfig(sequence_length=50, embargo_ms=2_000)


def run_all(data):
    runs = [pipeline.replay_symbol(data, s, small_config()) for s in ("BTCUSDT", "ETHUSDT")]
    m = pipeline.build_from_runs(data / "ml", [r["run_id"] for r in runs], LCFG, DCFG)
    return runs, m


def test_end_to_end_multi_symbol(data):
    runs, m = run_all(data)
    assert all(r["status"] == "complete" and r["hours_total"] == 2 for r in runs)
    assert all(r["stats"]["depth_events_applied"] >= 2_400 for r in runs)
    assert m["symbols"] == ["BTCUSDT", "ETHUSDT"]
    assert all(m["samples"][s] > 0 for s in ("train", "val", "test"))
    out = data / "ml" / "sequences" / m["dataset_id"]
    assert validate_dataset(out) == []
    x, y = SequenceDataset(out, "train").materialize(0, 4)
    assert x.shape == (4, 50, m["input_size"]) and set(y) <= {0, 1, 2}
    report = quality_report(data, m["dataset_id"])
    assert report["total_raw_events"] > 5_000
    assert report["dataset"]["valid_sequences"] == sum(m["samples"].values())
    assert set(report["dataset"]["label_counts"]["train"]["per_symbol"]) == set(m["symbols"])


def test_rerun_is_reused_and_creates_no_duplicates(data):
    runs, m = run_all(data)
    files = sorted((data / "ml").rglob("*.parquet"))
    runs2, m2 = run_all(data)
    assert all(r.get("reused") for r in runs2) and m2 == m
    assert sorted((data / "ml").rglob("*.parquet")) == files
    forced = pipeline.replay_symbol(data, "BTCUSDT", small_config(), force=True)
    assert forced["output_digest"] == runs[0]["output_digest"]
    assert sorted((data / "ml").rglob("*.parquet")) == files


def test_interrupted_replay_resumes_to_identical_output(data, tmp_path_factory):
    whole = pipeline.replay_symbol(data, "BTCUSDT", small_config())
    expected = whole["output_digest"]
    calls = []

    def stop_after_first_hour():
        calls.append(1)
        return len(calls) > 1

    part = pipeline.replay_symbol(data, "BTCUSDT", small_config(), force=True,
                                  should_stop=stop_after_first_hour)
    assert part["status"] == "interrupted" and part["hours_done"] == 1
    with pytest.raises(pipeline.PipelineError, match="not complete"):
        list(pipeline.iter_segments(data / "ml", part | {"status": "interrupted"}))
    done = pipeline.replay_symbol(data, "BTCUSDT", small_config())
    assert done["status"] == "complete" and done["output_digest"] == expected


def test_speed_does_not_change_results(data):
    a = pipeline.replay_symbol(data, "BTCUSDT", small_config())
    b = pipeline.replay_symbol(data, "BTCUSDT", small_config(), force=True, speed=100_000.0)
    assert a["output_digest"] == b["output_digest"]


def test_date_range_and_overlap_protection(data):
    lo, hi = START + 60_000, START + 150_000
    r = pipeline.replay_symbol(data, "BTCUSDT", small_config(), start_ms=lo, end_ms=hi)
    seg = list(pipeline.iter_segments(data / "ml", r))
    ts = np.concatenate([s["ts"] for s in seg])
    assert ts.min() >= lo and ts.max() < hi
    full = pipeline.replay_symbol(data, "BTCUSDT", small_config())
    assert full["run_id"] != r["run_id"]
    with pytest.raises(pipeline.PipelineError, match="overlap"):
        pipeline.build_from_runs(data / "ml", [r["run_id"], full["run_id"]], LCFG, DCFG)


def test_closed_range_keeps_its_run_id_while_capture_continues(data):
    kw = {"start_ms": START + 10_000, "end_ms": START + 20_000, "tail_ms": 5_000}
    first = pipeline.replay_symbol(data, "BTCUSDT", small_config(), **kw)
    later = Market.run(50, seed=99, start_ms=START + 3 * HOUR)
    capture(data / "raw", later)
    again = pipeline.replay_symbol(data, "BTCUSDT", small_config(), **kw)
    assert again["run_id"] == first["run_id"] and again["reused"]


def test_storage_gap_records_exclude_the_window(data):
    record = {"window_start_ns": (START + 100_000) * 10**6,
              "window_end_ns": (START + 101_000) * 10**6, "lost_rows": {"trades": 3}}
    meta = data / "raw" / "_meta"
    meta.mkdir(parents=True)
    (meta / "gaps.jsonl").write_text(json.dumps(record) + "\n")
    r = pipeline.replay_symbol(data, "BTCUSDT", small_config())
    assert r["exclusion_windows"] == 1
    for s in pipeline.iter_segments(data / "ml", r):
        assert not np.any((s["ts"] >= START + 90_000) & (s["ts"] <= START + 111_000))


def test_replay_failure_is_recorded(data, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(pipeline, "write_table", boom)
    with pytest.raises(OSError):
        pipeline.replay_symbol(data, "BTCUSDT", small_config())
    assert "disk full" in quality_report(data)["replay_failures"][0]["error"]


def test_schema_version_is_checked(data):
    r = pipeline.replay_symbol(data, "BTCUSDT", small_config())
    f = next((data / "ml" / "mid_path").rglob("*.parquet"))
    table = pq.ParquetFile(f).read()
    old = store.PATH_SCHEMA.with_metadata({store.VERSION_KEY: "0"})
    pq.write_table(store.pa.Table.from_pydict(table.to_pydict(), schema=old), f)
    with pytest.raises(store.SchemaVersionError):
        list(pipeline.iter_segments(data / "ml", r))


def test_execution_research_tables_roundtrip(tmp_path):
    row = {"candidate_id": "c1", "replay_run_id": "r", "symbol": "BTCUSDT",
           "decision_ts_ms": 1, "segment_id": 0, "side": "buy", "limit_price": 1.0,
           "offset_ticks": 0, "tick_size": 0.1, "quantity": 1.0, "lifetime_ms": 1000}
    path = tmp_path / "c.parquet"
    store.write_execution_records(path, store.CANDIDATE_SCHEMA, [row])
    assert store.read_columns(path, store.CANDIDATE_SCHEMA)["candidate_id"] == ["c1"]


def test_raw_validation_counts_breaks(tmp_path):
    m = Market.run(200, start_ms=START)
    del m.depths[100]
    del m.trades[50:53]
    capture(tmp_path / "raw", m)
    counts = validate_raw(tmp_path / "raw", "BTCUSDT")["counts"]
    assert counts["depth_sequence_breaks"] == 1 and counts["trades_missing"] == 3


def test_cli_commands(data, tmp_path, capsys):
    config = tmp_path / "cfg.json"
    config.write_text(json.dumps({
        "replay": {"warmup_ms": 30000}, "features": {"baseline_min_span_ms": 2000},
        "extended": {"levels": 100},
        "labels": {"horizons_ms": [1000, 5000], "vol_lookback_ms": 20000},
        "dataset": {"sequence_length": 50, "embargo_ms": 2000},
    }))

    def cli(*args):
        code = main([*args, "--data-dir", str(data)])
        return code, json.loads(capsys.readouterr().out)

    assert cli("inspect")[1][0]["hours_with_depth_or_trades"] == 2
    assert cli("validate-raw", "--symbols", "BTCUSDT")[0] == 0
    code, runs = cli("replay", "--symbols", "BTCUSDT", "--config", str(config))
    assert code == 0 and runs[0]["status"] == "complete"
    rid = runs[0]["run_id"]
    assert cli("runs")[1][0]["run_id"] == rid
    assert cli("labels", "--runs", rid, "--config", str(config))[0] == 0
    code, built = cli("build", "--runs", rid, "--config", str(config))
    ds = built["dataset_id"]
    assert code == 0 and cli("validate-dataset", "--dataset", ds)[1]["ok"]
    assert cli("label-distribution", "--dataset", ds)[0] == 0
    assert cli("report", "--dataset", ds)[0] == 0
    code, failed = cli("replay", "--symbols", "NOPEUSDT")
    assert code == 1 and "no order-book baselines" in failed[0]["error"]


def test_unknown_config_key_is_an_error(tmp_path):
    p = tmp_path / "c.json"
    p.write_text('{"labels": {"up_mult": 2}}')
    with pytest.raises(ConfigError):
        load_configs(p)
