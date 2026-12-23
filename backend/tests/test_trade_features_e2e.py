"""Trade-dependent features: readiness, replay delivery, and the capture-to-dataset chain.

All data is deterministic synthetic data; nothing here exercises a live exchange.
"""

import math
import shutil

import numpy as np
import pytest

from app.analytics.extended import ExtendedConfig
from app.analytics.features import FeatureConfig, FeatureEngine
from app.ml import cli, pipeline
from app.ml import inspect_data as insp
from app.ml.config import ReplayConfig
from app.ml.feature_schema import feature_specs
from app.ml.pipeline import InsufficientDataError, PipelineError
from tests.ml_helpers import Market, replay, small_config
from tests.test_ml_pipeline import DCFG, LCFG, START, capture

SIX = [
    "bid_absorption_score", "bid_absorption_duration_ms",
    "ask_absorption_score", "ask_absorption_duration_ms",
    "sweep_levels_signed", "sweep_move_bps_signed",
]
SPAN = 10_000


def _engine():
    return FeatureEngine(FeatureConfig(baseline_min_span_ms=SPAN, extended=ExtendedConfig(levels=50)))


def _ladder(shift=0.0):
    bids = [(round(100.0 - 0.1 * i, 1), 5.0) for i in range(30)]
    asks = [(round(100.1 + shift + 0.1 * i, 1), 5.0) for i in range(30)]
    return bids, asks


def _run(eng, t0, t1, *, trade_every=1, qty=0.1, buy=None, shift=0.0):
    """Drive the engine on a 100 ms grid; return the last snapshot."""
    snap = None
    for k, t in enumerate(range(t0, t1, 100)):
        eng.on_book(t, *_ladder(shift))
        if k % trade_every == 0:
            eng.on_trade(t, 100.0, qty, (k % 2 == 0) if buy is None else buy)
        snap = eng.snapshot(t)
    return snap


def test_six_features_are_unavailable_before_warmup_and_valid_after():
    eng = _engine()
    early = _run(eng, 0, SPAN - 1_000)
    assert not eng.baseline_ready(SPAN - 1_000)
    assert all(early.features[n] is None for n in SIX)  # unavailable, NOT zero
    late = _run(eng, SPAN - 1_000, SPAN + 2_000)
    assert eng.baseline_ready(SPAN + 2_000)
    assert all(late.features[n] is not None and math.isfinite(late.features[n]) for n in SIX)
    assert all(late.features[n] == 0.0 for n in SIX)  # quiet market: a genuine, valid zero


def test_no_trades_means_the_six_features_never_become_available():
    eng = _engine()
    for t in range(0, 3 * SPAN, 100):
        eng.on_book(t, *_ladder())
        snap = eng.snapshot(t)
    assert not eng.baseline_ready(3 * SPAN)
    assert all(snap.features[n] is None for n in SIX)


def test_heavy_one_sided_selling_into_a_stable_book_gives_bid_absorption():
    eng = _engine()
    _run(eng, 0, 15_000)  # baseline of small alternating trades
    snaps = []
    for t in range(15_000, 19_000, 100):
        eng.on_book(t, *_ladder())
        eng.on_trade(t, 100.0, 3.0, False)  # large aggressive sells, price does not move
        snaps.append(eng.snapshot(t))
    last = snaps[-1].features
    assert last["bid_absorption_score"] > 0 and last["ask_absorption_score"] == 0.0
    assert last["bid_absorption_duration_ms"] > snaps[3].features["bid_absorption_duration_ms"] >= 0


@pytest.mark.parametrize("is_buy", [True, False])
def test_sweep_has_the_sign_of_its_aggressor(is_buy):
    eng = _engine()
    _run(eng, 0, 15_000)
    # an aggressive burst that clears many levels and moves the mid far beyond 1 bp
    shift = 1.0 if is_buy else -1.0
    for t in range(15_000, 15_800, 100):
        bids, asks = _ladder()
        if is_buy:
            asks = _ladder(shift)[1]
        else:
            bids = [(round(100.0 + shift - 0.1 * i, 1), 5.0) for i in range(30)]
            asks = [(round(100.1 + shift + 0.1 * i, 1), 5.0) for i in range(30)]
        eng.on_book(t, bids, asks)
        eng.on_trade(t, 100.0, 8.0, is_buy)
        snap = eng.snapshot(t)
    sign = 1 if is_buy else -1
    assert sign * snap.features["sweep_levels_signed"] >= 3
    assert sign * snap.features["sweep_move_bps_signed"] > 1.0


def _names(cfg):
    return [s.name for s in feature_specs(cfg.features)]


def test_warm_means_every_trade_feature_is_measurable_even_if_warmup_is_shorter():
    """warm-up (5 s) shorter than the trade baseline (20 s): the old flag marked rows warm
    while the six features were still unavailable."""
    cfg = small_config(
        warmup_ms=5_000,
        features=FeatureConfig(baseline_min_span_ms=20_000, extended=ExtendedConfig(levels=100)),
    )
    m = Market.run(900)
    _, out = replay(m, cfg)
    idx = [_names(cfg).index(n) for n in SIX]
    first_trade = m.trades[0].trade_time_ms
    warm = [o for o in out.observations if o.warm]
    cold_unavailable = [o for o in out.observations if o.ts_ms - first_trade < 20_000]
    assert warm and cold_unavailable
    for o in warm:
        assert o.ts_ms - first_trade >= 20_000
        assert all(math.isfinite(o.values[i]) for i in idx)
    for o in cold_unavailable:
        assert not o.warm and all(math.isnan(o.values[i]) for i in idx)  # kept NaN, not 0


def test_trades_reach_every_segment_engine_and_each_segment_warms_up_on_its_own():
    cfg = small_config(
        warmup_ms=5_000,
        features=FeatureConfig(baseline_min_span_ms=15_000, extended=ExtendedConfig(levels=100)),
    )
    m = Market(seed=5)
    m.baseline()
    for i in range(1_200):
        m.step()
        if i == 520:
            m.baseline()
    depths = m.depths[:500] + m.depths[505:]  # five depth events lost -> new segment
    engine, out = replay(m, cfg, depths=depths)
    assert [s.end_reason for s in out.segments] == ["depth_sequence_gap", "end_of_data"]
    assert engine.stats["trades_applied"] > 0
    idx = [_names(cfg).index(n) for n in SIX]
    for seg in out.segments:
        warm = [o for o in out.observations if o.segment_id == seg.segment_id and o.warm]
        assert warm, f"segment {seg.segment_id} never became warm: trades did not reach it"
        assert all(o.ts_ms - seg.start_ms >= 15_000 for o in warm)  # fresh engine each time
        assert all(math.isfinite(o.values[i]) for o in warm for i in idx)


def test_replay_counts_trades_that_arrive_with_no_open_segment():
    m = Market.run(300)
    engine, _ = replay(m, trades=[m.trades[0]] + m.trades)  # a duplicate is ignored
    assert engine.stats["trades_applied"] + engine.stats["trades_without_book"] == len(m.trades)


# ------------------------------------------------------------- capture -> dataset (parquet)


@pytest.fixture(scope="module")
def good_capture(tmp_path_factory):
    root = tmp_path_factory.mktemp("good")
    capture(root / "raw", Market.run(4_800, seed=11, start_ms=START))  # 8 min incl. an hour edge
    return root


def test_production_defaults_produce_valid_split_and_dataset_from_trades_and_depth(good_capture):
    cfg = ReplayConfig()  # 60 s warm-up and 60 s trade baseline, as in production
    run = pipeline.replay_symbol(good_capture, "BTCUSDT", cfg)
    assert run["stats"]["trades_applied"] > 0 and not run["warnings"]
    audit = insp.feature_null_report(good_capture / "ml", run["run_id"])
    assert audit["ok"], audit["problems"]
    assert audit["warm_rows"] > 1_000
    assert all(audit["null_warm_rows"].get(n, 0) == 0 for n in SIX)  # unexplained nulls: none
    assert all(audit["null_non_warm_rows"].get(n, 0) > 0 for n in SIX)  # warm-up nulls kept

    ds = pipeline.build_from_runs(good_capture / "ml", [run["run_id"]], LCFG, DCFG)
    n = ds["samples"]
    assert n["train"] > 0 and n["val"] > 0 and n["test"] > 0
    assert all(ds["missing_feature_fraction"][name] == 0.0 for name in SIX)
    assert ds["warm_rows"] > 0
    from app.ml.dataset import validate_dataset

    assert validate_dataset(good_capture / "ml" / "sequences" / ds["dataset_id"]) == []

    # temporal leakage: splits are chronological, separated by label reach plus embargo
    base = good_capture / "ml" / "sequences" / ds["dataset_id"]
    ts = {s: np.load(base / f"samples_{s}.npz")["ts_ms"] for s in ("train", "val", "test")}
    reach = max(LCFG.horizons_ms)
    assert ts["train"].max() + reach + DCFG.embargo_ms <= ts["val"].min()
    assert ts["val"].max() + reach + DCFG.embargo_ms <= ts["test"].min()


@pytest.fixture(scope="module")
def trade_less_capture(tmp_path_factory):
    root = tmp_path_factory.mktemp("notrades")
    m = Market.run(1_500, seed=11, start_ms=START)
    m.trades.clear()
    capture(root / "raw", m)
    assert not (root / "raw" / "trades").exists()
    return root


def test_validate_raw_flags_a_capture_without_trades(trade_less_capture, good_capture, capsys):
    bad = insp.validate_raw(trade_less_capture / "raw", "BTCUSDT", None, None)
    assert not bad["ok"] and any("NO aggregate trades" in p for p in bad["problems"])
    good = insp.validate_raw(good_capture / "raw", "BTCUSDT", None, None)
    assert good["ok"] and good["counts"]["trades"] > 0
    assert cli.main(["validate-raw", "--symbols", "BTCUSDT", "--data-dir", str(trade_less_capture)]) == 1
    assert cli.main(["validate-raw", "--symbols", "BTCUSDT", "--data-dir", str(good_capture)]) == 0


def test_replay_refuses_a_trade_less_capture_with_an_actionable_message(trade_less_capture):
    with pytest.raises(PipelineError, match="NO aggregate-trade files.*/market"):
        pipeline.replay_symbol(trade_less_capture, "BTCUSDT", small_config())


def test_zero_sample_dataset_is_a_clear_error_not_a_success(trade_less_capture, tmp_path, capsys):
    root = tmp_path / "d"
    shutil.copytree(trade_less_capture, root)
    cfg = small_config()
    run = pipeline.replay_symbol(root, "BTCUSDT", cfg, allow_no_trades=True)
    assert run["warnings"] and "no aggregate trade" in run["warnings"][0]
    with pytest.raises(InsufficientDataError) as err:
        pipeline.build_from_runs(root / "ml", [run["run_id"]], LCFG, DCFG)
    msg = str(err.value)
    assert "0 trades reached the feature engine" in msg and "/market" in msg
    assert cli.main(["build", "--data-dir", str(root), "--runs", run["run_id"]]) == 1
    assert "build failed" in capsys.readouterr().err
    audit = insp.feature_null_report(root / "ml", run["run_id"])
    assert not audit["ok"] and any("no warm rows" in p for p in audit["problems"])
