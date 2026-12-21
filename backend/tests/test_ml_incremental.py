"""Incremental dataset preparation and the Parquet export, on synthetic captures only.

No real market data is used anywhere: sessions come from the seeded random-walk ``Market`` of
``tests/ml_helpers.py`` written through the same Parquet writers as the live collector.
"""

import dataclasses
import json
import shutil
from dataclasses import dataclass, field

import pytest

pytest.importorskip("pyarrow")
pytest.importorskip("polars")

import numpy as np
import pyarrow.parquet as pq

from app.ml import pipeline
from app.ml.cli import main
from app.ml.config import ConfigError, DatasetConfig, LabelConfig
from app.ml.dataset import normalize, transform
from app.ml.incremental import (
    IncrementalConfig,
    IncrementalError,
    Ledger,
    load_incremental_config,
    plan_symbol,
    prepare,
    validate_export,
)
from app.ml.store import HOUR_MS
from app.storage.schemas import baseline_row, depth_row, trade_row
from app.storage.writer import ParquetStreamWriter
from tests.ml_helpers import Market, small_config

START = 1_700_000_000_000 - 1_700_000_000_000 % HOUR_MS + HOUR_MS - 90_000  # crosses an hour
H0 = START - START % HOUR_MS
DAY = 24 * HOUR_MS
LCFG = LabelConfig(horizons_ms=(1_000, 5_000), vol_lookback_ms=20_000)
DCFG = DatasetConfig(sequence_length=50, embargo_ms=2_000)


@dataclass
class Part:
    depths: list = field(default_factory=list)
    trades: list = field(default_factory=list)
    baselines: list = field(default_factory=list)


def capture(root, market):
    writers = {s: ParquetStreamWriter(root, s, 10**9) for s in ("depth", "trades", "baselines")}
    for d in market.depths:
        assert writers["depth"].add(depth_row(d, "binance_usdm"))
    for t in market.trades:
        assert writers["trades"].add(trade_row(t, "binance_usdm"))
    for b in market.baselines:
        assert writers["baselines"].add(baseline_row(b.snapshot, "binance_usdm", b.recv_time_ns))
    for w in writers.values():
        w.flush()


def session(start_ms, seed, steps=2400, symbol="BTCUSDT", id_offset=0):
    """One capture session. Binance update/trade ids grow over time, so sessions on different
    days get different id offsets."""
    m = Market(seed, symbol, start_ms)
    m.u += id_offset
    m.trade_id += id_offset
    m.baseline()
    for _ in range(steps):
        m.step()
    return m


def split_at(m, boundary_ms):
    """Cut one stream at an hour boundary exactly the way the storage partitions it (depth by
    event time, trades by trade time)."""
    before = Part([d for d in m.depths if d.event_time_ms < boundary_ms],
                  [t for t in m.trades if t.trade_time_ms < boundary_ms], list(m.baselines))
    after = Part([d for d in m.depths if d.event_time_ms >= boundary_ms],
                 [t for t in m.trades if t.trade_time_ms >= boundary_ms])
    return before, after


def run(root, **kw):
    return prepare(root, None, small_config(), LCFG, DCFG, None, IncrementalConfig(), **kw)


def files_state(root):
    return {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in root.rglob("*") if p.is_file()}


def read_export(summary, variant):
    import pandas as pd

    d = __import__("pathlib").Path(summary["export"]["dir"]) / variant
    return (json.loads((d / "manifest.json").read_text()),
            pd.read_parquet(d / "observations.parquet"), pd.read_parquet(d / "samples.parquet"), d)


@pytest.fixture()
def two_days(tmp_path):
    capture(tmp_path / "raw", session(START, 1))
    capture(tmp_path / "raw", session(START + DAY, 2, id_offset=10**6))
    return tmp_path


# ---------------------------------------------------------------- planning (no replay)


def fake_ledger(tmp_path, units=()):
    ledger = Ledger(tmp_path, "pid", {}, True)
    for u in units:
        ledger.units[u["run_id"]] = u
    return ledger


def hours(*hs, fp="a"):
    return {H0 + h * HOUR_MS: {"fp": f"{fp}{h}", "files": 3} for h in hs}


def unit(run_id, hs, fp="a", status="active"):
    hs_ms = [H0 + h * HOUR_MS for h in hs]
    return {"run_id": run_id, "symbol": "BTCUSDT", "status": status, "hours": hs_ms,
            "start_ms": hs_ms[0], "end_ms": hs_ms[-1] + HOUR_MS,
            "hour_fingerprints": {str(h): f"{fp}{(h - H0) // HOUR_MS}" for h in hs_ms}}


def test_plan_groups_contiguous_hours_and_splits_on_gaps(tmp_path):
    ledger = fake_ledger(tmp_path)
    plan, rep = plan_symbol("BTCUSDT", hours(0, 1, 2, 5, 6, 20), ledger, IncrementalConfig())
    assert [(len(p.hours), p.start_ms - H0, p.end_ms - H0) for p in plan] == [
        (3, 0, 3 * HOUR_MS), (2, 5 * HOUR_MS, 7 * HOUR_MS), (1, 20 * HOUR_MS, 21 * HOUR_MS)]
    assert all(p.context_floor_ms == p.start_ms - HOUR_MS for p in plan)  # nothing before them
    merged, _ = plan_symbol("BTCUSDT", hours(0, 1, 2, 5, 6, 20), ledger,
                            IncrementalConfig(merge_gap_hours=2))
    assert [len(p.hours) for p in merged] == [5, 1]  # the 2-hour hole is tolerated, 13 h is not
    capped, _ = plan_symbol("BTCUSDT", hours(0, 1, 2, 3, 4), ledger,
                            IncrementalConfig(max_unit_hours=2))
    assert [len(p.hours) for p in capped] == [2, 2, 1]
    assert rep["hours_to_process"] == 6


def test_plan_skips_processed_hours_and_keeps_context_for_adjacent_blocks(tmp_path):
    ledger = fake_ledger(tmp_path, [unit("u1", [0, 1, 2])])
    plan, rep = plan_symbol("BTCUSDT", hours(0, 1, 2, 3, 4), ledger, IncrementalConfig())
    assert [(len(p.hours), p.start_ms - H0) for p in plan] == [(2, 3 * HOUR_MS)]
    assert plan[0].context_floor_ms is None  # hour 2 exists: the replay needs its context
    assert rep["hours_already_processed"] == 3 and rep["changed_units"] == []


def test_plan_changed_hour_replaces_whole_unit_and_merges_new_adjacent_hours(tmp_path):
    ledger = fake_ledger(tmp_path, [unit("u1", [0, 1, 2])])
    raw = hours(0, 1, 2, 3)
    raw[H0 + HOUR_MS] = {"fp": "changed", "files": 4}
    plan, rep = plan_symbol("BTCUSDT", raw, ledger, IncrementalConfig())
    assert len(plan) == 1 and len(plan[0].hours) == 4 and plan[0].replaces == ["u1"]
    assert rep["changed_units"] == ["u1"]


def test_plan_never_rebuilds_a_unit_whose_raw_data_was_deleted(tmp_path):
    ledger = fake_ledger(tmp_path, [unit("u1", [0, 1, 2])])
    raw = hours(0, 2)
    raw[H0] = {"fp": "changed", "files": 4}
    plan, rep = plan_symbol("BTCUSDT", raw, ledger, IncrementalConfig())
    assert plan == [] and rep["changed_units"] == [] and rep["warnings"]


def test_plan_ignores_superseded_units(tmp_path):
    ledger = fake_ledger(tmp_path, [unit("old", [0, 1], status="superseded")])
    plan, _ = plan_symbol("BTCUSDT", hours(0, 1), ledger, IncrementalConfig())
    assert [len(p.hours) for p in plan] == [2]


def test_incremental_config_validation_and_json_section(tmp_path):
    with pytest.raises(ConfigError):
        IncrementalConfig(merge_gap_hours=-1)
    path = tmp_path / "c.json"
    path.write_text(json.dumps({"incremental": {"merge_gap_hours": 2, "session_gap_ms": 1000}}))
    cfg = load_incremental_config(path, {"max_unit_hours": 6, "session_gap_ms": None})
    assert (cfg.merge_gap_hours, cfg.max_unit_hours, cfg.session_gap_ms) == (2, 6, 1000)
    path.write_text(json.dumps({"incremental": {"nonsense": 1}}))
    with pytest.raises(ConfigError, match="unknown"):
        load_incremental_config(path)


# ------------------------------------------------------------------ end to end


def test_sessions_on_different_days_form_one_dataset_with_segments_per_session(two_days):
    r = run(two_days)
    assert len(r["new_units"]) == 2 and r["active_units"] == 2
    for variant in ("normalized", "not_normalized"):
        m, obs, samples, d = read_export(r, variant)
        assert validate_export(d) == []
        seg = pq.read_table(d / "segments.parquet").to_pandas()
        assert len(seg) == 2 and list(seg["gap_kind"]) == ["first", "session_gap"]
        assert seg["gap_before_ms"].iloc[1] > DAY - HOUR_MS  # the pause is kept, not filled
        assert m["continuity"]["per_symbol"]["BTCUSDT"]["session_gaps"] == 1
        # every window sits inside one segment and is contiguous on the 100 ms grid
        ts, sid = obs["ts_ms"].to_numpy(), obs["segment_id"].to_numpy()
        a, b = samples["start_row"].to_numpy(), samples["end_row"].to_numpy()
        assert np.all(sid[a] == sid[b]) and np.all(ts[b] - ts[a] == 49 * 100)
        assert not obs.duplicated(["symbol", "ts_ms"]).any()
        assert m["integrity"]["duplicate_observations"] == 0
    assert {"train", "val", "test"} == set(read_export(r, "normalized")[2]["split"])


def test_both_variants_have_identical_samples_labels_timestamps_and_splits(two_days):
    r = run(two_days)
    mn, on, sn, dn = read_export(r, "normalized")
    mr, orr, sr, dr = read_export(r, "not_normalized")
    assert (dn / "samples.parquet").read_bytes() == (dr / "samples.parquet").read_bytes()
    assert sn.equals(sr) and mn["splits"] == mr["splits"] and mn["labels"] == mr["labels"]
    assert mn["features"]["columns"] == mr["features"]["columns"]
    cols = mn["features"]["columns"]
    assert list(on.columns[5:]) == cols and list(orr.columns[5:]) == cols
    assert on[["row_id", "ts_ms", "timestamp", "symbol", "segment_id"]].equals(
        orr[["row_id", "ts_ms", "timestamp", "symbol", "segment_id"]])
    assert mn["normalization"]["applied"] and not mr["normalization"]["applied"]
    assert (dn / "normalization.json").exists() and not (dr / "normalization.json").exists()


def test_normalization_is_fitted_on_training_windows_only_and_reproduces_variant_a(two_days):
    r = run(two_days)
    mn, on, sn, dn = read_export(r, "normalized")
    _, orr, _, _ = read_export(r, "not_normalized")
    ds = two_days / "ml" / "sequences" / mn["dataset_id"]
    base = json.loads((ds / "manifest.json").read_text())
    norm = json.loads((dn / "normalization.json").read_text())
    runs = [pipeline.load_manifest(two_days / "ml", u["run_id"]) for u in
            [{"run_id": x["run_id"]} for x in base["provenance"]["runs"]]]
    specs = pipeline.specs_from_manifest(runs[0])
    n_base, L_ = len(specs), 50
    # statistics recomputed from the raw variant, from rows inside TRAIN windows only
    train = sn[sn["split"] == "train"]
    covered = np.zeros(len(orr), bool)
    for a, b in zip(train["start_row"], train["end_row"], strict=True):
        covered[a:b + 1] = True
    raw = orr.iloc[:, 5:5 + n_base].to_numpy(np.float64)
    masks = {s.name: orr[f"{s.name}__valid"].to_numpy() for s in specs if s.missing == "mask"}
    raw_nan = raw.copy()
    for j, s in enumerate(specs):
        if s.name in masks:
            raw_nan[masks[s.name] == 0, j] = np.nan
    t = transform(raw_nan, specs)
    g = norm["groups"]["BTCUSDT"]
    mean = np.nanmean(t[covered], axis=0)
    assert np.allclose(mean, g["mean"], rtol=1e-6, atol=1e-6)
    z = normalize(t, np.asarray(g["mean"]), np.asarray(g["std"]), specs, norm["clip"])
    # rows inside sample windows (warm-up rows with undefined required features hold 0 in both
    # variants and never enter a window); B is float32, so low-variance features differ ~1e-4
    in_window = np.zeros(len(orr), bool)
    for a, b in zip(sn["start_row"], sn["end_row"], strict=True):
        in_window[a:b + 1] = True
    assert in_window.sum() > 1_000
    assert np.allclose(z[in_window], on.iloc[:, 5:].to_numpy(np.float32)[in_window], atol=5e-3)
    # labels are never touched by normalization
    assert set(sn["label"]) <= {0, 1, 2}
    assert base["sequence_length"] == L_


def test_rerun_without_new_data_changes_nothing(two_days):
    r1 = run(two_days)
    state = files_state(two_days / "ml")
    r2 = run(two_days)
    assert r2["new_units"] == [] and r2["dataset_id"] == r1["dataset_id"]
    assert r2["symbol_reports"]["BTCUSDT"]["hours_to_process"] == 0
    after = files_state(two_days / "ml")
    changed = [p.name for p, v in after.items()
               if state.get(p) != v and p.name not in ("latest.json", "ledger.json",
                                                       "history.jsonl", "file_cache.json")]
    assert changed == []


def test_new_session_only_processes_new_hours_and_keeps_old_outputs(two_days):
    r1 = run(two_days)
    old_units = {u["run_id"] for u in r1["new_units"]}
    state = files_state(two_days / "ml")
    capture(two_days / "raw", session(START + 3 * DAY, 3, id_offset=2 * 10**6))
    r2 = run(two_days)
    assert len(r2["new_units"]) == 1 and r2["active_units"] == 3
    # a new session has its own baseline: no earlier session is replayed as warm-up context
    assert r2["new_units"][0]["hours_replayed"] == r2["new_units"][0]["raw_hours"]
    assert r2["dataset_id"] != r1["dataset_id"] and r2["superseded_units"] == []
    after = files_state(two_days / "ml")
    for p, v in state.items():  # nothing existing was rewritten or removed
        if p.name not in ("latest.json", "ledger.json", "history.jsonl", "file_cache.json"):
            assert after.get(p) == v, p
    assert (two_days / "ml" / "exports" / r1["dataset_id"] / "export_summary.json").exists()
    ledger = json.loads(next((two_days / "ml" / "accumulated").rglob("ledger.json")).read_text())
    assert old_units <= {k for k, u in ledger["units"].items() if u["status"] == "active"}
    # the accumulated dataset grew and contains the old observations unchanged
    _, o1, _, _ = read_export(r1, "normalized")
    _, o2, _, _ = read_export(r2, "normalized")
    assert len(o2) > len(o1)
    assert set(o1["ts_ms"]) <= set(o2["ts_ms"])
    assert not o2.duplicated(["symbol", "ts_ms"]).any()


def test_unit_without_the_floor_would_replay_the_earlier_session(two_days):
    """Control for ``context_floor_ms``: the plain replay starts at the previous session's baseline."""
    pipeline.replay_symbol(two_days, "BTCUSDT", small_config())  # whole range, for reference
    start = START + DAY - START % HOUR_MS % HOUR_MS
    start = (START + DAY) - (START + DAY) % HOUR_MS
    plain = pipeline.replay_symbol(two_days, "BTCUSDT", small_config(), start_ms=start,
                                   end_ms=start + 2 * HOUR_MS)
    floored = pipeline.replay_symbol(two_days, "BTCUSDT", small_config(), start_ms=start,
                                     end_ms=start + 2 * HOUR_MS, context_floor_ms=start - HOUR_MS)
    assert plain["hours_total"] == 4 and floored["hours_total"] == 2
    assert plain["run_id"] != floored["run_id"]


def test_capture_continued_in_a_new_hour_equals_one_shot_replay(tmp_path):
    """Session part 1 is processed, part 2 (the next hour) arrives later. The second unit gets
    the earlier hour as context, so its observations are bit-identical to a single replay."""
    m = session(H0 + 50 * 60_000, 5, steps=7_000)
    boundary = H0 + HOUR_MS
    first, second = split_at(m, boundary)
    inc_root, one_shot = tmp_path / "inc", tmp_path / "one"
    capture(inc_root / "raw", first)
    r1 = run(inc_root)
    capture(inc_root / "raw", second)
    r2 = run(inc_root)
    assert len(r2["new_units"]) == 1 and r2["superseded_units"] == []
    assert r2["new_units"][0]["raw_hours"] == 1 and r2["new_units"][0]["hours_replayed"] == 2
    capture(one_shot / "raw", m)
    whole = pipeline.replay_symbol(one_shot, "BTCUSDT", small_config(), start_ms=boundary,
                                   end_ms=boundary + HOUR_MS)
    part = pipeline.replay_symbol(inc_root, "BTCUSDT", small_config(), start_ms=boundary,
                                  end_ms=boundary + HOUR_MS)

    def rows(root, meta):
        segs = list(pipeline.iter_segments(root / "ml", meta))
        return np.concatenate([s["ts"] for s in segs]), np.concatenate([s["X"] for s in segs])

    ta, xa = rows(one_shot, whole)
    tb, xb = rows(inc_root, part)
    assert len(ta) > 1_000 and np.array_equal(ta, tb)
    assert np.array_equal(xa, xb, equal_nan=True)
    assert r1["dataset_id"] != r2["dataset_id"]
    _, obs, samples, d = read_export(r2, "normalized")
    assert validate_export(d) == [] and not obs.duplicated(["symbol", "ts_ms"]).any()


def test_hour_that_gains_a_file_supersedes_its_unit_without_duplicates(tmp_path):
    m = session(START, 7, steps=1_500)
    first = Part(m.depths, m.trades, m.baselines)
    capture(tmp_path / "raw", first)
    r1 = run(tmp_path)
    n0, t0 = len(m.depths), len(m.trades)
    for _ in range(1_500):
        m.step()
    capture(tmp_path / "raw", Part(m.depths[n0:], m.trades[t0:]))  # same hours, new part files
    r2 = run(tmp_path)
    assert len(r2["new_units"]) == 1 and len(r2["superseded_units"]) == 1
    assert r2["active_units"] == 1
    ledger = json.loads(next((tmp_path / "ml" / "accumulated").rglob("ledger.json")).read_text())
    assert sorted(u["status"] for u in ledger["units"].values()) == ["active", "superseded"]
    _, o1, _, _ = read_export(r1, "normalized")
    _, o2, _, d2 = read_export(r2, "normalized")
    assert len(o2) > len(o1) and not o2.duplicated(["symbol", "ts_ms"]).any()
    assert validate_export(d2) == []
    # old exports are still there, byte for byte
    assert validate_export(tmp_path / "ml" / "exports" / r1["dataset_id"] / "normalized") == []


def test_renamed_files_are_not_reprocessed_but_duplicated_content_is_deduplicated(two_days):
    r1 = run(two_days)
    _, o1, s1, _ = read_export(r1, "normalized")
    f = sorted((two_days / "raw" / "depth").rglob("*.parquet"))[0]
    renamed = f.with_name("renamed-" + f.name)
    f.rename(renamed)
    r2 = run(two_days)
    assert r2["new_units"] == [] and r2["dataset_id"] == r1["dataset_id"]  # content unchanged
    shutil.copy(renamed, renamed.with_name("copy-of-" + f.name))  # overlapping re-download
    r3 = run(two_days)
    assert len(r3["new_units"]) == 1 and len(r3["superseded_units"]) == 1
    _, o3, s3, d3 = read_export(r3, "normalized")
    assert len(o3) == len(o1) and len(s3) == len(s1)  # replay drops the duplicate events
    assert not o3.duplicated(["symbol", "ts_ms"]).any() and validate_export(d3) == []


def test_processed_data_survives_deleting_its_raw_files(two_days):
    r1 = run(two_days)
    shutil.rmtree(two_days / "raw" / "depth")
    shutil.rmtree(two_days / "raw" / "trades")
    capture(two_days / "raw", session(START + 3 * DAY, 3, id_offset=2 * 10**6))
    r2 = run(two_days)
    assert r2["active_units"] == 3 and len(r2["new_units"]) == 1
    _, o1, _, _ = read_export(r1, "normalized")
    _, o2, _, _ = read_export(r2, "normalized")
    assert set(o1["ts_ms"]) <= set(o2["ts_ms"])


def test_gap_inside_a_session_splits_segments_and_no_window_crosses_it(tmp_path):
    m = Market(9, "BTCUSDT", START)
    m.baseline()
    for _ in range(1_000):
        m.step()
    cut_lo = len(m.depths)
    for _ in range(100):
        m.step()
    m.baseline()  # the live system resynchronizes after the hole ...
    snap = m.baselines[-1]  # ... with lastUpdateId inside the next event, as Binance serves it
    m.baselines[-1] = dataclasses.replace(
        snap, snapshot=dataclasses.replace(snap.snapshot, last_update_id=m.u + 1))
    del m.depths[cut_lo:]  # these depth events never reached storage
    for _ in range(1_400):
        m.step()
    capture(tmp_path / "raw", m)
    r = run(tmp_path)
    assert len(r["new_units"]) == 1  # one session, one unit, but two segments
    mn, obs, samples, d = read_export(r, "normalized")
    seg = pq.read_table(d / "segments.parquet").to_pandas()
    assert len(seg) == 2 and seg["gap_kind"].iloc[1] == "quality_break"
    assert validate_export(d) == []
    gap_end = int(seg["end_ts_ms"].iloc[0])
    ts = obs["ts_ms"].to_numpy()
    a, b = samples["start_row"].to_numpy(), samples["end_row"].to_numpy()
    assert not np.any((ts[a] <= gap_end) & (ts[b] > gap_end))
    assert mn["rejections"].get("decision_in_warmup", 0) > 0  # the new segment warms up again


def test_dry_run_reports_the_plan_and_changes_no_outputs(two_days):
    r = run(two_days, dry_run=True)
    assert r["dry_run"] and len(r["symbol_reports"]["BTCUSDT"]["planned_units"]) == 2
    assert not (two_days / "ml" / "runs").exists() and not (two_days / "ml" / "exports").exists()


def test_changing_the_pipeline_configuration_starts_a_separate_accumulation(two_days):
    run(two_days)
    other = prepare(two_days, None, small_config(warmup_ms=40_000), LCFG, DCFG, None,
                    IncrementalConfig())
    assert len(other["new_units"]) == 2
    assert len(list((two_days / "ml" / "accumulated").iterdir())) == 2


def test_validate_export_detects_modified_files(two_days):
    r = run(two_days)
    d = two_days / "ml" / "exports" / r["dataset_id"] / "not_normalized"
    assert validate_export(d) == []
    with open(d / "samples.parquet", "ab") as fh:
        fh.write(b"tamper")
    assert any("checksum" in p for p in validate_export(d))


def test_only_one_preparation_may_run_at_a_time(two_days):
    from app.ml.incremental import _Lock

    ledger_dir = two_days / "ml" / "accumulated" / "x"
    with _Lock(ledger_dir):
        with pytest.raises(IncrementalError, match="another preparation"):
            _Lock(ledger_dir).__enter__()
    with _Lock(ledger_dir):  # released afterwards
        pass


def test_cli_prepare_and_validate_export(two_days, capsys):
    cfg = two_days / "small.json"
    cfg.write_text(json.dumps({
        "features": {"baseline_min_span_ms": 2000}, "extended": {"levels": 100},
        "replay": {"warmup_ms": 30000},
        "labels": {"horizons_ms": [1000, 5000], "primary_horizon_ms": 5000,
                   "vol_lookback_ms": 20000},
        "dataset": {"sequence_length": 50, "embargo_ms": 2000},
        "incremental": {"session_gap_ms": 600000},
    }))
    assert main(["prepare", "--data-dir", str(two_days), "--config", str(cfg)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["export"]["variants"].keys() == {"normalized", "not_normalized"}
    assert main(["validate-export", "--dir", out["export"]["dir"]]) == 0
    assert main(["prepare", "--data-dir", str(two_days), "--config", str(cfg), "--dry-run"]) == 0
    assert main(["prepare", "--data-dir", str(two_days / "empty"), "--config", str(cfg)]) == 1


def test_impulse_onset_labels_export(two_days):
    from app.ml.config import impulse_config_from

    icfg = impulse_config_from({"vol_lookback_ms": 20_000, "neutral_spacing_ms": 2_000,
                                "neutral_horizon_ms": 2_000, "neutral_cooldown_ms": 1_000})
    r = prepare(two_days, None, small_config(), LCFG, DCFG, icfg, IncrementalConfig())
    for variant in ("normalized", "not_normalized"):
        m, _, s, d = read_export(r, variant)
        assert m["labels"]["method"] == "impulse_onset" and validate_export(d) == []
        assert {"movement_start_ts", "confirmation_ts", "strength"} <= set(s.columns)
