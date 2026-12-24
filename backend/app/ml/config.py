"""Configuration and version identifiers of the offline pipeline.

Every output id is a hash of (configuration, version, source-code fingerprint, source
data), so a change in any of them produces a new output instead of overwriting an old one.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.analytics.extended import ExtendedConfig
from app.analytics.features import FeatureConfig

SCHEMA_VERSION = 1
REPLAY_VERSION = "1.0.0"
LABEL_VERSION = "1.0.0"  # legacy first-passage labels (labels.py); unchanged
IMPULSE_LABEL_VERSION = "2.3.0"  # directional samples include completed false breakouts
DATASET_VERSION = "1.0.0"


class ConfigError(ValueError):
    pass


def research_feature_config() -> FeatureConfig:
    """The live FeatureEngine configuration with the additional research features on."""
    return FeatureConfig(extended=ExtendedConfig(levels=1000))


@dataclass(frozen=True)
class ReplayConfig:
    cadence_ms: int = 100
    warmup_ms: int = 60_000
    max_book_age_ms: int = 1_000
    check_trade_gaps: bool = True  # assumes aggregate-trade ids are consecutive
    gap_pad_ms: int = 10_000  # padding around storage-loss windows (local clock)
    features: FeatureConfig = field(default_factory=research_feature_config)

    def __post_init__(self) -> None:
        if self.cadence_ms <= 0 or self.warmup_ms < 0 or self.max_book_age_ms <= 0:
            raise ConfigError("cadence and book age must be positive, warm-up non-negative")


@dataclass(frozen=True)
class LabelConfig:
    horizons_ms: tuple[int, ...] = (1_000, 3_000, 5_000, 10_000)
    primary_horizon_ms: int = 5_000
    vol_method: str = "realized"  # or "atr"
    vol_lookback_ms: int = 60_000
    vol_sample_ms: int = 1_000
    up_multiplier: float = 1.5
    down_multiplier: float = 1.5
    min_move_bps: float = 1.0
    round_trip_fee_bps: float = 10.0  # assumption; set to your own fee tier
    cost_multiple: float = 0.0  # barrier >= cost_multiple * (fees + spread); 0 disables
    ambiguity_interval_ms: int = 100
    ambiguity_policy: str = "drop"  # or "neutral"

    def __post_init__(self) -> None:
        if not self.horizons_ms or min(self.horizons_ms) <= 0:
            raise ConfigError("horizons must be positive")
        if self.primary_horizon_ms not in self.horizons_ms:
            raise ConfigError("primary_horizon_ms must be one of horizons_ms")
        if self.vol_method not in ("realized", "atr"):
            raise ConfigError("vol_method must be 'realized' or 'atr'")
        if self.ambiguity_policy not in ("drop", "neutral"):
            raise ConfigError("ambiguity_policy must be 'drop' or 'neutral'")
        if self.vol_sample_ms <= 0 or self.vol_lookback_ms < 2 * self.vol_sample_ms:
            raise ConfigError("volatility lookback must cover at least two samples")
        if min(self.up_multiplier, self.down_multiplier, self.cost_multiple) < 0:
            raise ConfigError("multipliers must be non-negative")
        if self.min_move_bps <= 0 or self.ambiguity_interval_ms <= 0:
            raise ConfigError("min_move_bps and ambiguity interval must be positive")
        if self.vol_method == "atr" and self.vol_lookback_ms < max(self.horizons_ms):
            raise ConfigError("ATR needs a lookback of at least the longest horizon")


@dataclass(frozen=True)
class ImpulseLabelConfig:
    """Impulse Onset Labeling (method ``impulse_onset``). See docs/ml/IMPULSE_ONSET_LABELS.md.

    A point is labelled UP (DOWN) when price makes a clean SHARP impulse from a recent local
    reference and then extends farther in the same direction. No market-wide reversal is
    required. The impulse and continuation have separate pullback limits. Distances are in
    basis points; ``multiplier`` x sigma is volatility-adjusted and ``*_min_bps`` is its floor.
    Every field can be set from the ``"impulse_labels"`` section
    of the config file or with ``--set name=value`` on the command line.
    """

    # --- volatility adjustment (past data only; sigma is measured at the movement origin)
    vol_method: str = "realized"  # or "atr"
    vol_lookback_ms: int = 60_000  # history used to measure sigma
    vol_sample_ms: int = 1_000  # sampling step of the realized estimator
    vol_horizon_ms: int = 0  # time scale sigma is quoted for; 0 = sharp_window_ms
    # --- onset: the first, still small, departure from the origin
    start_reference: str = "origin"  # movement_start_ts is the "origin" or the "onset" crossing
    onset_multiplier: float = 0.5
    onset_min_bps: float = 0.5
    # --- step 1, sharp: a fast move away from the point
    sharp_multiplier: float = 1.5
    sharp_min_bps: float = 2.0
    sharp_window_ms: int = 1_000  # the sharp distance must be covered within this time
    # --- step 2, continuation: additional movement required after the sharp impulse peak
    significant_multiplier: float = 3.0
    significant_min_bps: float = 4.0
    continuation_window_ms: int = 10_000  # time allowed, after the sharp move, to get there
    impulse_pullback_fraction: float = 0.0  # default: no retracement during the sharp impulse
    pullback_fraction: float = 0.1  # continuation give-back allowed, as a share of the sharp distance
    round_trip_fee_bps: float = 10.0  # assumption; used only with cost_multiple
    cost_multiple: float = 0.0  # additional continuation >= cost_multiple * (fees + spread); 0 disables
    # --- after it is confirmed: how far it is followed (peak and strength metadata)
    max_duration_ms: int = 20_000  # a movement is followed at most this long after its origin
    reversal_fraction: float = 0.5  # movement ends when this fraction of its gain is given back
    strong_multiplier: float = 5.0
    strong_min_bps: float = 8.0
    # --- samples placed before a qualifying movement
    onset_lead_ms: int = 100  # the decision is at least this long before movement_start_ts
    event_samples: int = 1  # decisions per movement, stepping back from the first
    event_sample_spacing_ms: int = 500
    # --- NEUTRAL samples, taken only from quiet periods
    neutral_horizon_ms: int = 5_000  # no movement may start this soon after a neutral decision
    neutral_cooldown_ms: int = 3_000  # quiet time required after a movement ends
    neutral_spacing_ms: int = 5_000  # minimum time between two neutral decisions

    def __post_init__(self) -> None:
        if self.vol_method not in ("realized", "atr"):
            raise ConfigError("vol_method must be 'realized' or 'atr'")
        if self.start_reference not in ("origin", "onset"):
            raise ConfigError("start_reference must be 'origin' or 'onset'")
        if self.vol_sample_ms <= 0 or self.vol_lookback_ms < 2 * self.vol_sample_ms:
            raise ConfigError("volatility lookback must cover at least two samples")
        if self.vol_horizon_ms < 0:
            raise ConfigError("vol_horizon_ms must be >= 0 (0 = sharp window)")
        if min(self.onset_multiplier, self.sharp_multiplier, self.significant_multiplier,
               self.strong_multiplier, self.cost_multiple) < 0:
            raise ConfigError("multipliers must be non-negative")
        if self.onset_min_bps <= 0:
            raise ConfigError("onset_min_bps must be positive")
        if self.sharp_multiplier < self.onset_multiplier or self.sharp_min_bps < self.onset_min_bps:
            raise ConfigError("the sharp distance must not be smaller than the onset distance")
        if (self.strong_multiplier < self.significant_multiplier
                or self.strong_min_bps < self.significant_min_bps):
            raise ConfigError("the strong distance must not be smaller than the significant distance")
        if self.sharp_window_ms <= 0 or self.continuation_window_ms <= 0:
            raise ConfigError("sharp_window_ms and continuation_window_ms must be positive")
        if self.max_duration_ms < self.sharp_window_ms + self.continuation_window_ms:
            raise ConfigError("max_duration_ms must cover sharp_window_ms + continuation_window_ms")
        if (not 0 <= self.impulse_pullback_fraction < 1
                or not 0 <= self.pullback_fraction < 1
                or not 0 < self.reversal_fraction < 1):
            raise ConfigError("impulse_pullback_fraction and pullback_fraction must be in [0, 1); "
                              "reversal_fraction must be in (0, 1)")
        if self.vol_method == "atr" and self.vol_lookback_ms < self.vol_scale_ms:
            raise ConfigError("ATR needs a lookback of at least the volatility time scale")
        if self.onset_lead_ms < 1 or self.event_samples < 1 or self.event_sample_spacing_ms < 1:
            raise ConfigError("onset_lead_ms, event_samples and event_sample_spacing_ms must be >= 1")
        if min(self.neutral_horizon_ms, self.neutral_spacing_ms) <= 0 or self.neutral_cooldown_ms < 0:
            raise ConfigError("neutral horizon and spacing must be positive, cooldown non-negative")

    @property
    def vol_scale_ms(self) -> int:
        return self.vol_horizon_ms or self.sharp_window_ms

    @property
    def qualify_ms(self) -> int:
        """Longest time from a movement's origin to its confirmation."""
        return self.sharp_window_ms + self.continuation_window_ms

    # The dataset builder only needs these three names from a label configuration.
    @property
    def horizons_ms(self) -> tuple[int, ...]:
        return (self.qualify_ms,)

    @property
    def primary_horizon_ms(self) -> int:
        return self.qualify_ms

    @property
    def reach_ms(self) -> int:
        """How far past a sample's decision time its label can depend on prices. Used to purge
        training samples whose labels would reach into the next split."""
        positive = self.onset_lead_ms + (self.event_samples - 1) * self.event_sample_spacing_ms
        return max(positive + self.max_duration_ms, self.neutral_horizon_ms)


@dataclass(frozen=True)
class DatasetConfig:
    sequence_length: int = 100
    stride: int = 1  # in grid steps
    train_fraction: float = 0.70
    val_fraction: float = 0.15
    embargo_ms: int = 300_000
    normalization: str = "per_symbol"  # or "global"
    clip: float = 10.0  # |z| clip after normalization
    reject_frozen_windows: bool = True

    def __post_init__(self) -> None:
        if self.sequence_length < 1 or self.stride < 1 or self.embargo_ms < 0:
            raise ConfigError("sequence_length/stride >= 1 and embargo >= 0 required")
        if not (0 < self.train_fraction < 1 and 0 <= self.val_fraction < 1):
            raise ConfigError("invalid split fractions")
        if self.train_fraction + self.val_fraction >= 1:
            raise ConfigError("train + validation fractions must leave room for test")
        if self.normalization not in ("per_symbol", "global"):
            raise ConfigError("normalization must be 'per_symbol' or 'global'")


def to_dict(cfg: Any) -> dict:
    return json.loads(json.dumps(dataclasses.asdict(cfg)))


def stable_hash(*parts: Any, length: int = 16) -> str:
    blob = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:length]


def code_fingerprint(*relative: str) -> str:
    """Hash of source files (relative to ``app/``), line-ending independent."""
    app_dir = Path(__file__).resolve().parents[1]
    h = hashlib.sha256()
    for rel in relative:
        p = app_dir / rel
        files = sorted(p.rglob("*.py")) if p.is_dir() else [p]
        for f in files:
            h.update(f.relative_to(app_dir).as_posix().encode())
            h.update(f.read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()[:16]


def replay_fingerprint() -> str:
    return code_fingerprint(
        "analytics", "orderbook", "utils/rolling.py", "ml/replay.py", "ml/feature_schema.py"
    )


def _build(cls: type, data: dict, base: Any = None) -> Any:
    known = {f.name for f in dataclasses.fields(cls)}
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"unknown {cls.__name__} keys: {sorted(unknown)}")
    kwargs = {k: tuple(v) if isinstance(v, list) else v for k, v in data.items()}
    return dataclasses.replace(base if base is not None else cls(), **kwargs)


def load_configs(path: Path | None) -> tuple[ReplayConfig, LabelConfig, DatasetConfig]:
    """JSON file with optional sections "replay", "features", "extended", "labels",
    "impulse_labels", "dataset", "incremental". Unknown keys are errors, so a typo cannot
    silently use a default. The impulse section is read by ``load_impulse_config`` and the
    incremental section by ``app.ml.incremental.load_incremental_config``."""
    data = {} if path is None else json.loads(Path(path).read_text(encoding="utf-8-sig"))
    unknown = set(data) - {"replay", "features", "extended", "labels", "impulse_labels", "dataset",
                           "incremental"}
    if unknown:
        raise ConfigError(f"unknown config sections: {sorted(unknown)}")
    feats = research_feature_config()
    ext = _build(ExtendedConfig, data.get("extended", {}), feats.extended)
    for nested in ("pressure", "absorption", "sweep", "extended"):
        if nested in data.get("features", {}):
            raise ConfigError(f"features.{nested} cannot be set from this file")
    feats = dataclasses.replace(_build(FeatureConfig, data.get("features", {}), feats),
                                extended=ext)
    rdata = dict(data.get("replay", {}))
    if "features" in rdata:
        raise ConfigError("use the top-level 'features' section")
    replay = _build(ReplayConfig, rdata, ReplayConfig(features=feats))
    return (
        replay,
        _build(LabelConfig, data.get("labels", {})),
        _build(DatasetConfig, data.get("dataset", {})),
    )


def load_impulse_config(
    path: Path | None, overrides: list[str] | None = None
) -> ImpulseLabelConfig:
    """``ImpulseLabelConfig`` from the optional ``"impulse_labels"`` section of the config
    file, then ``name=value`` overrides (e.g. ``onset_multiplier=0.4``) on top."""
    data = {} if path is None else json.loads(Path(path).read_text(encoding="utf-8-sig"))
    section = dict(data.get("impulse_labels", {}))
    return impulse_config_from(section, overrides)


def impulse_config_from(
    values: dict | None = None, overrides: list[str] | None = None
) -> ImpulseLabelConfig:
    """Build a validated configuration; values are coerced to each field's type."""
    merged = dict(values or {})
    for item in overrides or []:
        name, sep, text = item.partition("=")
        if not sep:
            raise ConfigError(f"override {item!r} must look like name=value")
        merged[name.strip()] = text.strip()
    types = {f.name: f.type for f in dataclasses.fields(ImpulseLabelConfig)}
    unknown = set(merged) - set(types)
    if unknown:
        raise ConfigError(f"unknown ImpulseLabelConfig keys: {sorted(unknown)}")
    coerced = {}
    for name, value in merged.items():
        kind = {"int": int, "float": float, "str": str}[str(types[name])]
        try:
            coerced[name] = kind(float(value)) if kind is int and not isinstance(value, int) else kind(value)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"{name}: cannot read {value!r} as {kind.__name__}") from exc
    return dataclasses.replace(ImpulseLabelConfig(), **coerced)
