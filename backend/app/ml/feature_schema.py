"""The ordered, deterministic mapping between FeatureEngine outputs and tensor columns.

Each model input has a transform and a missing-value policy:

* ``required``  a missing value rejects the observation (and every window containing it).
* ``mask``      the feature is legitimately undefined at times (no trades, no wall, book
                list truncated...). It is stored as 0 after normalization and accompanied
                by a ``<name>__valid`` column (1 = observed).

Absolute-price features and the process-cumulative CVD are deliberately not model inputs
(listed in ``EXCLUDED`` with the reason); their price-relative versions are used instead.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.analytics.features import FeatureConfig

NONE, LOG, SLOG = "none", "log1p", "signed_log1p"
REQ, MASK = "required", "mask"

EXCLUDED = {
    "mid": "absolute price",
    "best_bid": "absolute price",
    "best_ask": "absolute price",
    "spread": "absolute price units (spread_bps is used)",
    "spread_change": "absolute price units (spread_change_bps is used)",
    "spread_vol": "absolute price units (spread_vol_bps is used)",
    "microprice": "absolute price",
    "microprice_dev": "absolute price units (micro_dev_bps is used)",
    "microprice_depth5": "absolute price",
    "cvd": "cumulative since segment start, non-stationary (delta_<window> is used)",
}


@dataclass(frozen=True, slots=True)
class FeatureSpec:
    name: str
    transform: str = NONE
    missing: str = REQ


def feature_specs(cfg: FeatureConfig) -> list[FeatureSpec]:
    s: list[FeatureSpec] = []

    def add(name: str, transform: str = NONE, missing: str = REQ) -> None:
        s.append(FeatureSpec(name, transform, missing))

    add("bid_qty_1", LOG)
    add("ask_qty_1", LOG)
    add("spread_bps", LOG)
    for n in cfg.depths:
        add(f"obi_{n}")
    add("obi_weighted_10")
    add("obi_bps", missing=MASK)
    windows = sorted(set(cfg.windows_ms) | {cfg.pressure_window_ms, cfg.absorption_window_ms})
    for w in windows:
        add(f"ofi_{w}", SLOG)
        add(f"ofi_scaled_{w}", SLOG, MASK)
        add(f"buy_vol_{w}", LOG)
        add(f"sell_vol_{w}", LOG)
        add(f"delta_{w}", SLOG)
        add(f"delta_ratio_{w}", missing=MASK)
        add(f"trades_{w}", LOG)
    add("book_events_per_s", LOG)
    add("trades_per_s", LOG)
    add("momentum_bps")
    for side in ("bid", "ask"):
        for kind in ("added", "withdrawn", "executed"):
            add(f"liq_{side}_{kind}_{cfg.pressure_window_ms}", LOG)
    add("liq_migration_bps", SLOG, MASK)
    add("bid_hhi")
    add("ask_hhi")
    add("bid_walls")
    add("ask_walls")
    x = cfg.extended
    if x is None:
        return s
    add("micro_dev_bps")
    add("micro_depth5_dev_bps", SLOG)
    add("spread_change_bps", SLOG)
    add("spread_vol_bps", LOG)
    add("spread_ratio_30000", LOG)
    for b in x.bands_bps:
        tag = f"{b:g}bps"
        add(f"depth_bid_{tag}", LOG, MASK)
        add(f"depth_ask_{tag}", LOG, MASK)
        add(f"band_imb_{tag}", missing=MASK)
    for side in ("bid", "ask"):
        add(f"largest_{side}_dist_bps", missing=MASK)
        add(f"largest_{side}_rel", LOG, MASK)
    for side in ("bid", "ask"):
        add(f"{side}_wall_nearest_bps", LOG, MASK)
        add(f"{side}_wall_max_ratio", LOG)
        add(f"{side}_wall_max_age_ms", LOG)
        add(f"{side}_wall_replenish_{x.wall_window_ms}", LOG)
    for side in ("bid", "ask"):
        add(f"depth_slope_{side}", LOG)
        add(f"withdraw_intensity_{side}", LOG)
        add(f"replenish_ratio_{side}", missing=MASK)
    for w in x.change_windows_ms:
        add(f"obi_1_chg_{w}")
        add(f"obi_5_chg_{w}")
        add(f"micro_chg_bps_{w}", SLOG)
    for w in x.return_windows_ms:
        add(f"ret_bps_{w}", SLOG)
    for w in x.vol_windows_ms:
        add(f"rvol_bps_{w}", LOG)
    add(f"buy_count_per_s_{x.flow_window_ms}", LOG)
    add(f"sell_count_per_s_{x.flow_window_ms}", LOG)
    add(f"large_trade_ratio_{x.large_trade_window_ms}", LOG, MASK)
    add(f"large_trade_count_{x.large_trade_window_ms}", LOG)
    add("impact_bps_per_depth", SLOG, MASK)
    for side in ("bid_absorption", "ask_absorption"):
        add(f"{side}_score")
        add(f"{side}_duration_ms", LOG)
    add("sweep_levels_signed", SLOG)
    add("sweep_move_bps_signed", SLOG)
    add("book_rate_ratio_30000", LOG)
    add("pressure_score", missing=MASK)
    add("pressure_quality", missing=MASK)
    return s


def check_engine_keys(keys, specs: list[FeatureSpec]) -> None:
    """Fail loudly if the engine produces a feature nobody classified (never drop silently)."""
    unknown = set(keys) - {s.name for s in specs} - set(EXCLUDED)
    if unknown:
        raise ValueError(f"unclassified FeatureEngine outputs: {sorted(unknown)}")


def column_names(specs: list[FeatureSpec]) -> list[str]:
    """Final tensor columns: all features in order, then the validity masks."""
    return [s.name for s in specs] + [f"{s.name}__valid" for s in specs if s.missing == MASK]
