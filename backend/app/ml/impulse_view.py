"""Pure query logic of the impulse-onset label explorer (NumPy only, no Parquet).

``label_view`` reads the stored tables and calls these functions, so everything that decides
what the explorer shows can be tested without any file. Nothing here computes or changes a
stored label; ``preview`` runs the detector on the stored price path with parameters chosen in
the UI and stores nothing.
"""

from __future__ import annotations

from collections.abc import Iterable

import numpy as np

from app.ml import labels as L
from app.ml import labels_impulse as LI
from app.ml.config import ImpulseLabelConfig

KINDS = ("UP", "DOWN", "NEUTRAL", "STRONG", "SMALL", "FALSE_BREAKOUT", "OVERLAP")
MAX_PREVIEW_MS = 30 * 60_000


def event_dict(e: LI.Event | dict) -> dict:
    """JSON-ready candidate movement (from the detector or from a stored row)."""
    if isinstance(e, dict):
        return {k: e[k] for k in EVENT_FIELDS if k in e}
    out = {k: getattr(e, k) for k in EVENT_FIELDS if hasattr(e, k)}
    out["label_name"] = L.CLASS_NAMES[e.label]
    out["strength_name"] = LI.STRENGTH_NAMES.get(e.strength)
    out["time_to_confirm_ms"] = e.time_to_confirm_ms
    return out


EVENT_FIELDS = (
    "event_id", "segment_id", "direction", "label_name", "outcome", "movement_start_ts",
    "origin_ts", "onset_ts", "sharp_ts", "confirmation_ts", "peak_ts", "end_ts", "origin_price",
    "onset_price", "sharp_price", "confirm_price", "peak_price", "sigma_bps", "onset_bps", "sharp_bps",
    "confirm_bps", "strong_bps",
    "peak_bps", "strength", "strength_name", "duration_ms", "time_to_confirm_ms",
)


def events_in_window(events: Iterable[dict], lo: int, hi: int) -> list[dict]:
    """Events whose [movement_start_ts, end_ts] meets [lo, hi)."""
    return [e for e in events if e["movement_start_ts"] < hi and e["end_ts"] >= lo]


def bucket_counts(
    sample_ts: np.ndarray, sample_label: np.ndarray, start: int, end: int, width: int
) -> dict[str, list[int]]:
    """Stored decisions per time bucket, in the shape of the legacy timeline. Decisions that
    were not selected are not stored, so ``UNLABELLED`` is always zero for this method."""
    n = -(-(end - start) // width)
    a, b = np.searchsorted(sample_ts, [start, end])
    slot = (sample_ts[a:b] - start) // width
    label = sample_label[a:b]
    count = lambda m: np.bincount(slot[m], minlength=n)[:n].astype(int).tolist()  # noqa: E731
    return {
        "UP": count(label == L.UP), "NEUTRAL": count(label == L.NEUTRAL),
        "DOWN": count(label == L.DOWN), "UNLABELLED": [0] * n,
    }


def _matches(kind: str, e: dict) -> bool:
    directional = e["outcome"] in (LI.MOVEMENT, LI.FALSE_BREAKOUT)
    movement = e["outcome"] == LI.MOVEMENT
    return {
        "UP": directional and e["direction"] > 0,
        "DOWN": directional and e["direction"] < 0,
        "STRONG": movement and e["strength"] == LI.STRONG,
        "SMALL": movement and e["strength"] == LI.SMALL,
        "FALSE_BREAKOUT": e["outcome"] == LI.FALSE_BREAKOUT,
        "OVERLAP": e["outcome"] == LI.OVERLAP_SUPPRESSED,
    }[kind]


def find(
    kind: str, direction: str, ts_ms: int, events: list[dict],
    sample_ts: np.ndarray, sample_label: np.ndarray,
) -> dict:
    """Next / previous movement of a kind by ``movement_start_ts`` (NEUTRAL: by decision time),
    in the shape of the legacy ``find`` result."""
    if kind not in KINDS or direction not in ("next", "prev"):
        raise ValueError(f"kind must be one of {KINDS}, direction next or prev")
    if kind == "NEUTRAL":
        starts = sample_ts[sample_label == L.NEUTRAL]
    else:
        starts = np.asarray(sorted(e["movement_start_ts"] for e in events if _matches(kind, e)),
                            np.int64)
    if direction == "next":
        i = int(np.searchsorted(starts, ts_ms, side="right"))
    else:
        i = int(np.searchsorted(starts, ts_ms, side="left")) - 1
    found = int(starts[i]) if 0 <= i < len(starts) else None
    return {"ts_ms": found, "episodes": int(len(starts)),
            "position": i + 1 if found is not None else None}


def nearest_event(events: list[dict], ts_ms: int) -> dict | None:
    """The event whose movement starts closest to ``ts_ms`` (any outcome)."""
    if not events:
        return None
    return min(events, key=lambda e: abs(e["movement_start_ts"] - ts_ms))


def summarize(events: Iterable[dict], samples: Iterable[tuple[int, int]]) -> dict:
    """Counts for comparing two configurations. ``samples`` = (label, event_index) pairs."""
    events = list(events)
    movements = [e for e in events if e["outcome"] == LI.MOVEMENT]
    directional = [e for e in events
                   if e["outcome"] in (LI.MOVEMENT, LI.FALSE_BREAKOUT)]
    labels = [label for label, _ in samples]
    return {
        "UP": sum(e["direction"] > 0 for e in directional),
        "DOWN": sum(e["direction"] < 0 for e in directional),
        "small": sum(e["strength"] == LI.SMALL for e in movements),
        "strong": sum(e["strength"] == LI.STRONG for e in movements),
        "false_breakout": sum(e["outcome"] == LI.FALSE_BREAKOUT for e in events),
        "overlap_suppressed": sum(e["outcome"] == LI.OVERLAP_SUPPRESSED for e in events),
        "incomplete": sum(e["outcome"] == LI.INCOMPLETE for e in events),
        "samples_UP": labels.count(L.UP), "samples_DOWN": labels.count(L.DOWN),
        "samples_NEUTRAL": labels.count(L.NEUTRAL),
        "median_time_to_confirm_ms": (
            float(np.median([e["time_to_confirm_ms"] for e in movements])) if movements else None),
        "median_peak_bps": (
            float(np.median([e["peak_bps"] for e in movements])) if movements else None),
    }


def preview(
    paths: dict[int, tuple[np.ndarray, np.ndarray]],
    segments: dict[int, dict],
    cfg: ImpulseLabelConfig,
    lo: int,
    hi: int,
    cadence_ms: int,
    warmup_ms: int,
) -> dict:
    """Run the detector with ``cfg`` over the stored price path, for [lo, hi).

    ``paths`` maps segment id to (ts, mid) and must start at least ``vol_lookback_ms`` before
    ``lo`` and run ``reach_ms`` past ``hi``, so that movements are verified and sized
    correctly. ``segments`` maps segment id to start_ms, ready_ms and valid_end_ms. The decision
    grid is every ``cadence_ms`` once warm. The spread is not read here, so a cost floor
    (``cost_multiple`` > 0) uses the fee only. Nothing is stored."""
    events: list[dict] = []
    samples: list[dict] = []
    flat: list[tuple[int, int]] = []
    for sid, (ts, mid) in sorted(paths.items()):
        seg = segments.get(sid)
        if seg is None or len(ts) < 2:
            continue
        warm_from = max(seg["start_ms"] + warmup_ms, seg["ready_ms"])
        first = max(lo, warm_from)
        first += (-first) % cadence_ms  # on the cadence grid
        obs = np.arange(first, min(hi, seg["valid_end_ms"] + 1), cadence_ms, dtype=np.int64)
        found = LI.detect_events(ts, mid, obs, np.zeros(len(obs)), seg["start_ms"],
                                 seg["valid_end_ms"], cfg)
        chosen = LI.select_samples(obs, found, seg["start_ms"], seg["valid_end_ms"], cfg)
        for k, e in enumerate(found):
            if lo <= e.movement_start_ts < hi:
                d = event_dict(e)
                d.update(segment_id=sid, event_id=sid * 1_000_000 + k)
                events.append(d)
        for s in chosen:
            if lo <= s.ts < hi:
                ev = found[s.event] if s.event >= 0 else None
                samples.append({
                    "ts_ms": s.ts, "label_name": L.CLASS_NAMES[s.label],
                    "role": "event" if ev else "neutral",
                    "event_id": sid * 1_000_000 + s.event if ev else None,
                    "lead_ms": ev.movement_start_ts - s.ts if ev else None,
                })
                flat.append((s.label, s.event))
    return {"events": events, "samples": samples, "summary": summarize(events, flat)}
