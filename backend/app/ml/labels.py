"""Volatility-adjusted first-passage (triple-barrier) movement labels on the mid-price.

For a decision at T with mid m0 and horizon H:
    sigma_H   volatility estimate from data at or before T only
    up_bps    max(k_up   * sigma_H, min_move_bps, cost_multiple * (fees + spread_T))
    down_bps  max(k_down * sigma_H, same floors)
    UP/DOWN   whichever of m0*(1+up) / m0*(1-down) the mid reaches first in (T, T+H]
    NEUTRAL   neither is reached
If both are first reached inside the same ``ambiguity_interval_ms`` bucket the order is
not considered resolvable: the label is dropped (default) or set to NEUTRAL.
A label needs the whole horizon inside one valid segment, otherwise it is rejected.
Future prices are used here only; nothing from this module is ever a model input.
See docs/ml/LABEL_GENERATION.md.
"""

from __future__ import annotations

import math

import numpy as np

from app.ml.config import LabelConfig

DOWN, NEUTRAL, UP, NO_LABEL = 0, 1, 2, -1
CLASS_NAMES = ("DOWN", "NEUTRAL", "UP")

OK, INCOMPLETE, NO_VOL, AMBIGUOUS = 0, 1, 2, 3
STATUS_NAMES = ("ok", "incomplete_future_horizon", "insufficient_volatility_history", "ambiguous")

FLOAT_COLS = (
    "decision_mid", "future_max", "future_min", "future_terminal",
    "realized_move_bps", "max_up_bps", "max_down_bps", "mfe_bps", "mae_bps",
    "sigma_bps", "up_barrier_bps", "down_barrier_bps", "upper_barrier", "lower_barrier",
)
INT_COLS = ("first_upper_cross_ms", "first_lower_cross_ms", "time_to_move_ms")


def volatility_bps(
    path_ts: np.ndarray, path_mid: np.ndarray, t: int, horizon_ms: int,
    segment_start: int, cfg: LabelConfig,
) -> float | None:
    """Expected movement scale (bps) over ``horizon_ms``, using the path up to ``t`` only.

    realized: sqrt(mean r^2) of log returns sampled every vol_sample_ms over the lookback,
              scaled by sqrt(horizon / sample)  (zero-mean, square-root-of-time).
    atr:      mean (high - low) / open, in bps, of consecutive past bars of length horizon.
    """
    start = t - cfg.vol_lookback_ms
    if start < segment_start:
        return None
    if cfg.vol_method == "realized":
        n = cfg.vol_lookback_ms // cfg.vol_sample_ms
        times = t - cfg.vol_sample_ms * np.arange(n, -1, -1)
        idx = np.searchsorted(path_ts, times, side="right") - 1
        if idx[0] < 0:
            return None
        r = np.diff(np.log(path_mid[idx]))
        return float(math.sqrt(np.mean(r * r)) * 1e4 * math.sqrt(horizon_ms / cfg.vol_sample_ms))
    bars = cfg.vol_lookback_ms // horizon_ms
    ranges = []
    for k in range(bars, 0, -1):
        lo, hi = t - k * horizon_ms, t - (k - 1) * horizon_ms
        i = int(np.searchsorted(path_ts, lo, side="right")) - 1
        j = int(np.searchsorted(path_ts, hi, side="right"))
        if i < 0:
            return None
        px = path_mid[i:j]
        ranges.append((px.max() - px.min()) / px[0] * 1e4)
    return float(np.mean(ranges)) if ranges else None


def label_segment(
    obs_ts: np.ndarray,
    obs_spread_bps: np.ndarray,
    path_ts: np.ndarray,
    path_mid: np.ndarray,
    segment_start: int,
    valid_end: int,
    horizon_ms: int,
    cfg: LabelConfig,
) -> dict[str, np.ndarray]:
    """Label every observation of ONE segment for one horizon. Arrays are time-sorted."""
    keep = path_ts <= valid_end  # nothing after the last trusted instant, ever
    path_ts, path_mid = path_ts[keep], path_mid[keep]
    n = len(obs_ts)
    out: dict[str, np.ndarray] = {
        "label": np.full(n, NO_LABEL, np.int8),
        "status": np.full(n, INCOMPLETE, np.int8),
        "ambiguous": np.zeros(n, np.bool_),
        **{c: np.full(n, np.nan) for c in FLOAT_COLS},
        **{c: np.full(n, -1, np.int64) for c in INT_COLS},
    }
    for k in range(n):
        t = int(obs_ts[k])
        if t + horizon_ms > valid_end:
            continue
        i0 = int(np.searchsorted(path_ts, t, side="right"))
        if i0 == 0:
            continue
        i1 = int(np.searchsorted(path_ts, t + horizon_ms, side="right"))
        m0 = float(path_mid[i0 - 1])
        sigma = volatility_bps(path_ts, path_mid, t, horizon_ms, segment_start, cfg)
        if sigma is None:
            out["status"][k] = NO_VOL
            continue
        floor = max(
            cfg.min_move_bps,
            cfg.cost_multiple * (cfg.round_trip_fee_bps + float(obs_spread_bps[k])),
        )
        up_bps = max(cfg.up_multiplier * sigma, floor)
        down_bps = max(cfg.down_multiplier * sigma, floor)
        upper, lower = m0 * (1 + up_bps / 1e4), m0 * (1 - down_bps / 1e4)
        fut, fut_ts = path_mid[i0:i1], path_ts[i0:i1]
        hi = max(m0, float(fut.max())) if len(fut) else m0
        lo = min(m0, float(fut.min())) if len(fut) else m0
        term = float(fut[-1]) if len(fut) else m0
        ups = np.flatnonzero(fut >= upper * (1 - 1e-12))
        downs = np.flatnonzero(fut <= lower * (1 + 1e-12))
        tu = int(fut_ts[ups[0]]) if len(ups) else -1
        td = int(fut_ts[downs[0]]) if len(downs) else -1
        status, label, ambiguous = OK, NEUTRAL, False
        if tu >= 0 and td >= 0:
            bucket = cfg.ambiguity_interval_ms
            ambiguous = (tu - t - 1) // bucket == (td - t - 1) // bucket
        if ambiguous:
            if cfg.ambiguity_policy == "drop":
                status, label = AMBIGUOUS, NO_LABEL
        elif tu >= 0 and (td < 0 or tu < td):
            label = UP
        elif td >= 0:
            label = DOWN
        up_exc, down_exc = (hi - m0) / m0 * 1e4, (m0 - lo) / m0 * 1e4
        out["label"][k], out["status"][k], out["ambiguous"][k] = label, status, ambiguous
        values = (
            m0, hi, lo, term, (term - m0) / m0 * 1e4, up_exc, down_exc,
            down_exc if label == DOWN else up_exc,
            up_exc if label == DOWN else down_exc,
            sigma, up_bps, down_bps, upper, lower,
        )
        for name, v in zip(FLOAT_COLS, values, strict=True):
            out[name][k] = v
        out["first_upper_cross_ms"][k] = tu
        out["first_lower_cross_ms"][k] = td
        if label == UP:
            out["time_to_move_ms"][k] = tu - t
        elif label == DOWN:
            out["time_to_move_ms"][k] = td - t
    return out
