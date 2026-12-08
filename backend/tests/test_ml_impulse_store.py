"""Impulse-onset labels on real storage: tables, explorer queries, preview, dataset, CLI.
Needs PyArrow and Polars (like the other storage tests)."""

import numpy as np
import pytest

pytest.importorskip("pyarrow")
pytest.importorskip("polars")
pytest.importorskip("websockets")

from app.ml import label_view as view  # noqa: E402
from app.ml import labels_impulse as LI  # noqa: E402
from app.ml.config import (  # noqa: E402
    DatasetConfig,
    ImpulseLabelConfig,
    LabelConfig,
)
from app.ml.pipeline import impulse_label_id, impulse_label_run, label_id  # noqa: E402
from app.ml.viewer import make_demo_data  # noqa: E402


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    d = tmp_path_factory.mktemp("impulse_demo")
    out = make_demo_data(d, minutes=6)
    return d, out["run_id"], out["impulse_label_id"], out


@pytest.fixture(scope="module")
def tables(demo):
    d, rid, lid, _ = demo
    _, base, _ = view._impulse_dir(d / "ml", rid, lid)
    return view._get_impulse(base)


def test_impulse_set_is_listed_beside_the_unchanged_legacy_set(demo):
    d, rid, lid, out = demo
    r = view.list_label_sets(d)
    assert r["sets"][0]["label_id"] == out["label_id"] == label_id(LabelConfig())
    (s,) = r["impulse_sets"]
    assert (s["method"], s["run_id"], s["label_id"]) == ("impulse_onset", rid, lid)
    assert lid == impulse_label_id(ImpulseLabelConfig()) and lid != out["label_id"]
    assert s["config"]["onset_multiplier"] == ImpulseLabelConfig().onset_multiplier
    assert s["cadence_ms"] == 100 and s["first_ts_ms"] < s["last_ts_ms"]


def test_stored_tables_follow_the_contract(demo, tables):
    d, rid, lid, _ = demo
    summary = impulse_label_run(d / "ml", rid, ImpulseLabelConfig())
    assert tables.events, "the synthetic market produces movements"
    outcomes = {o: sum(e["outcome"] == o for e in tables.events) for o in LI.OUTCOMES}
    assert outcomes == summary["outcomes"]
    by_id = {e["event_id"]: e for e in tables.events}
    for e in tables.events:
        assert e["movement_start_ts"] <= e["onset_ts"] <= e["confirmation_ts"] <= e["peak_ts"]
        assert e["onset_ts"] <= e["sharp_ts"] <= e["confirmation_ts"]
        assert e["onset_bps"] <= e["sharp_bps"] <= e["confirm_bps"] <= e["strong_bps"]
        assert e["label_name"] in ("UP", "DOWN") and e["direction"] in (1, -1)
        assert (e["strength"] == -1) == (e["outcome"] != LI.MOVEMENT)
    counts = {"UP": 0, "DOWN": 0, "NEUTRAL": 0}
    for r in tables.samples:
        counts[r["label_name"]] += 1
        if r["role"] == "event":
            e = by_id[r["event_id"]]
            assert e["outcome"] == LI.MOVEMENT and e["label_name"] == r["label_name"]
            # the model input ends strictly before the movement starts
            assert r["decision_ts_ms"] < r["movement_start_ts"] == e["movement_start_ts"]
            assert r["lead_ms"] == e["movement_start_ts"] - r["decision_ts_ms"] >= 100
            assert r["confirmation_ts"] == e["confirmation_ts"]
        else:
            assert r["label_name"] == "NEUTRAL" and r["event_id"] is None
            assert r["movement_start_ts"] is None and r["strength"] == -1
    assert counts == summary["samples"]


def test_timeline_reports_events_and_decisions_in_the_window(demo, tables):
    d, rid, lid, _ = demo
    s = view.list_label_sets(d)["impulse_sets"][0]
    t = view.impulse_timeline(d, rid, lid, s["first_ts_ms"], 600_000, 200)
    assert t["path"] and t["method"] == "impulse_onset"
    stored = [r for r in tables.samples
              if s["first_ts_ms"] <= r["decision_ts_ms"] < t["end_ms"]]
    assert t["decisions"] == len(stored)
    for name, label in (("UP", "UP"), ("DOWN", "DOWN"), ("NEUTRAL", "NEUTRAL")):
        assert sum(t["counts"][name]) == sum(r["label_name"] == label for r in stored)
    assert {e["event_id"] for e in t["events"]} <= {e["event_id"] for e in tables.events}
    onsets = [e["movement_start_ts"] for e in t["events"]]
    assert onsets == sorted(onsets)


def test_find_and_event_detail(demo, tables):
    d, rid, lid, _ = demo
    first = view.impulse_find(d, rid, lid, "UP", "next", 0)
    if first["ts_ms"] is None:
        pytest.skip("no UP movement in this synthetic run")
    assert first["ts_ms"] == min(e["movement_start_ts"] for e in tables.events
                                 if e["outcome"] == LI.MOVEMENT and e["direction"] > 0)
    with pytest.raises(view.BadRequest):
        view.impulse_find(d, rid, lid, "MEDIUM", "next", 0)
    x = view.impulse_event(d, rid, lid, first["ts_ms"])
    e, lv = x["event"], x["levels"]
    assert e["movement_start_ts"] == first["ts_ms"]
    assert lv["origin"] < lv["onset"] <= lv["sharp"] <= lv["confirm"] <= lv["strong"]
    assert x["path"] and all(x["start_ms"] <= p[0] <= x["end_ms"] for p in x["path"])
    assert all(dc["ts_ms"] < e["movement_start_ts"] for dc in x["decisions"])
    if x["inputs_ts_ms"] is not None:
        assert x["inputs_ts_ms"] < e["movement_start_ts"]  # features shown are pre-onset


def test_preview_with_the_stored_parameters_reproduces_the_stored_events(demo, tables):
    """Scanning from the segment start with the stored parameters must find the same
    movements as the stored labels (this also proves the preview is the same algorithm)."""
    d, rid, lid, _ = demo
    ml = d / "ml"
    manifest = view.load_manifest(ml, rid)
    seg = next(iter(view._segments(ml, manifest).values()))
    lo, window = seg["start_ms"], 240_000
    out = view.impulse_preview(d, rid, lo, window, {})
    key = lambda e: (e["movement_start_ts"], e["direction"], e["outcome"])  # noqa: E731
    cut = lo + window - 30_000  # events near the window end depend on data beyond it
    mine = {key(e) for e in out["events"] if e["movement_start_ts"] < cut}
    stored = {key(e) for e in tables.events if lo <= e["movement_start_ts"] < cut}
    assert mine == stored and mine


def test_preview_with_other_parameters_changes_the_result_and_validates_them(demo):
    d, rid, _, _ = demo
    ml = d / "ml"
    seg = next(iter(view._segments(ml, view.load_manifest(ml, rid)).values()))
    a = view.impulse_preview(d, rid, seg["start_ms"], 240_000, {})
    b = view.impulse_preview(d, rid, seg["start_ms"], 240_000,
                             {"sharp_multiplier": 3.0, "significant_multiplier": 5.0,
                              "strong_multiplier": 7.0})
    assert b["summary"]["UP"] + b["summary"]["DOWN"] < a["summary"]["UP"] + a["summary"]["DOWN"]
    assert b["config"]["sharp_multiplier"] == 3.0
    for bad in ({"sharp_multiplier": 0.1}, {"nonsense": 1}, {"max_duration_ms": 10}):
        with pytest.raises(view.BadRequest):
            view.impulse_preview(d, rid, seg["start_ms"], 240_000, bad)
    with pytest.raises(view.BadRequest):
        view.impulse_preview(d, rid, seg["start_ms"], 3 * 60 * 60_000, {})


def test_dataset_built_from_impulse_labels_validates(demo):
    from app.ml.dataset import validate_dataset
    from app.ml.pipeline import build_from_runs

    d, rid, _, out = demo
    if out["impulse_outcomes"][LI.MOVEMENT] < 3:
        pytest.skip("too few movements in this synthetic run")
    m = build_from_runs(d / "ml", [rid], LabelConfig(),
                        DatasetConfig(sequence_length=20, embargo_ms=1_000), False,
                        impulse_cfg=ImpulseLabelConfig())
    assert m["label_method"] == "impulse_onset"
    assert validate_dataset(d / "ml" / "sequences" / m["dataset_id"]) == []
    z = np.load(d / "ml" / "sequences" / m["dataset_id"] / "events.npz")
    assert len(z["movement_start_ts"]) == sum(out["impulse_outcomes"].values())


def test_cli_selects_the_method_and_applies_overrides():
    pytest.importorskip("pydantic_settings")
    from app.ml import cli
    from app.ml.config import ConfigError

    a = cli.build_parser().parse_args(
        ["labels", "--runs", "r", "--method", "impulse_onset", "--set", "onset_multiplier=0.4",
         "--set", "sharp_window_ms=800"])
    cfg = cli._impulse_config(a)
    assert (cfg.onset_multiplier, cfg.sharp_window_ms) == (0.4, 800)
    legacy = cli.build_parser().parse_args(["labels", "--runs", "r"])
    assert legacy.method == "first_passage" and cli._impulse_config(legacy) is None
    bad = cli.build_parser().parse_args(["labels", "--runs", "r", "--set", "onset_multiplier=1"])
    with pytest.raises(ConfigError):
        cli._impulse_config(bad)
