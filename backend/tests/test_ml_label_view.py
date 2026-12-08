"""Label explorer queries must report exactly what was stored. Needs PyArrow and Polars."""

import json

import pytest

pytest.importorskip("pyarrow")
pytest.importorskip("polars")
pytest.importorskip("websockets")

from app.ml import label_view as view
from app.ml.pipeline import iter_segments, load_manifest
from app.ml.viewer import make_demo_data


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    d = tmp_path_factory.mktemp("demo")
    out = make_demo_data(d, minutes=4)
    return d, out["run_id"], out["label_id"], out


def test_sets_are_listed_and_marked_simulated(demo):
    d, rid, lid, out = demo
    r = view.list_label_sets(d)
    assert r["simulated"] and r["sets"][0]["run_id"] == rid and r["sets"][0]["label_id"] == lid
    assert r["sets"][0]["per_horizon_ms"] == out["per_horizon_ms"]


def test_timeline_counts_add_up_to_the_summary(demo):
    d, rid, lid, out = demo
    s = view.list_label_sets(d)["sets"][0]
    t = view.timeline(d, rid, lid, 5000, s["first_ts_ms"], 600_000, 200)
    for name in ("UP", "NEUTRAL", "DOWN"):
        assert sum(t["counts"][name]) == out["per_horizon_ms"]["5000"][name]
    assert t["path"] and all(s["first_ts_ms"] <= p[0] <= t["end_ms"] for p in t["path"])


def test_detail_is_consistent_with_its_own_path(demo):
    d, rid, lid, _ = demo
    first = view.list_label_sets(d)["sets"][0]["first_ts_ms"]
    for kind in ("UP", "DOWN", "NEUTRAL"):
        hit = view.find(d, rid, lid, 5000, kind, first - 1)
        assert hit["ts_ms"] is not None, kind
        x = view.detail(d, rid, lid, 5000, hit["ts_ms"])
        row = next(r for r in x["horizons"] if r["horizon_ms"] == 5000)
        assert row["label_name"] == kind
        past = [m for t, m in x["path"] if t <= x["ts_ms"]]
        future = [(t, m) for t, m in x["path"] if x["ts_ms"] < t <= x["ts_ms"] + 5000]
        assert past[-1] == row["decision_mid"]
        up = next((t for t, m in future if m >= row["upper_barrier"] * (1 - 1e-12)), None)
        down = next((t for t, m in future if m <= row["lower_barrier"] * (1 + 1e-12)), None)
        assert up == row["first_upper_cross_ms"] and down == row["first_lower_cross_ms"]
        assert x["inputs"]["values"]["spread_bps"] > 0


def test_find_steps_through_episodes_both_ways(demo):
    d, rid, lid, _ = demo
    first = view.list_label_sets(d)["sets"][0]["first_ts_ms"]
    a = view.find(d, rid, lid, 5000, "UP", first - 1)
    b = view.find(d, rid, lid, 5000, "UP", a["ts_ms"])
    assert b["ts_ms"] > a["ts_ms"] + 100 and b["position"] == a["position"] + 1
    assert view.find(d, rid, lid, 5000, "UP", b["ts_ms"], "prev")["ts_ms"] == a["ts_ms"]


def test_path_never_passes_a_segment_valid_end(demo):
    d, rid, lid, _ = demo
    manifest = load_manifest(d / "ml", rid)
    seg = next(iter(iter_segments(d / "ml", manifest)))
    got = view.mid_path(d / "ml", manifest, seg["start_ms"], seg["valid_end_ms"] + 60_000)
    assert max(t for _, t, _ in got) <= seg["valid_end_ms"]


def test_unlabelled_decisions_serialise_as_strict_json(demo):
    d, rid, lid, _ = demo
    last = view.list_label_sets(d)["sets"][0]["last_ts_ms"]
    x = view.detail(d, rid, lid, 10_000, last)
    row = next(r for r in x["horizons"] if r["horizon_ms"] == 10_000)
    assert row["status_name"] == "incomplete_future_horizon" and row["upper_barrier"] is None
    json.dumps(x, allow_nan=False)


def test_bad_requests_are_refused(demo, tmp_path):
    d, rid, lid, _ = demo
    with pytest.raises(view.BadRequest):
        view.timeline(d, "../../etc", lid, 5000, 0, 60_000)
    with pytest.raises(view.BadRequest):
        view.detail(d, rid, lid, 1234, 0)
    with pytest.raises(view.NotFound):
        view.detail(d, "0" * 16, lid, 5000, 0)
    with pytest.raises(RuntimeError, match="empty directory"):
        make_demo_data(d, minutes=1)
    assert view.list_label_sets(tmp_path) == {"sets": [], "impulse_sets": [], "simulated": False}


def test_timeline_impulses_are_episode_starts_at_their_stored_mid(demo):
    d, rid, lid, _ = demo
    s = view.list_label_sets(d)["sets"][0]
    t = view.timeline(d, rid, lid, 5000, s["first_ts_ms"], 600_000, 200)
    assert t["impulses"], "demo data contains UP and DOWN moves"
    for kind in ("UP", "DOWN"):
        # the same episodes the Find buttons step through
        found, ts = [], s["first_ts_ms"] - 1
        while (hit := view.find(d, rid, lid, 5000, kind, ts))["ts_ms"] is not None:
            found.append(hit["ts_ms"])
            ts = hit["ts_ms"]
        mine = [m["ts_ms"] for m in t["impulses"] if m["direction"] == kind]
        assert mine == [x for x in found if t["start_ms"] <= x < t["end_ms"]]
    for m in t["impulses"][:20]:
        x = view.detail(d, rid, lid, 5000, m["ts_ms"])
        row = next(r for r in x["horizons"] if r["horizon_ms"] == 5000)
        assert x["ts_ms"] == m["ts_ms"] and row["label_name"] == m["direction"]
        assert row["decision_mid"] == m["price"]


def test_impulse_start_code_breaks_runs_on_label_change_and_time_gap():
    import numpy as np

    from app.ml.impulses import impulse_start_code

    ts = np.array([0, 100, 200, 400, 500, 600, 700])
    label = np.array([2, 2, 0, 0, 0, 2, 2], np.int8)  # gap between 200 and 400
    assert impulse_start_code(ts, label, 100).tolist() == [1, 0, -1, -1, 0, 1, 0]
