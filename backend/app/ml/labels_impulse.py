"""Impulse Onset Labeling: movement labels on the mid-price (method ``impulse_onset``).

The legacy labels (``labels.py``) ask, for every timestamp, "which barrier is touched first?".
This method asks: **does a sharp move start from this point and then carry on?** Movements
are found on the price path first; training samples are derived from them afterwards.

A point (the *origin*) starts an UP movement (DOWN is the mirror image) when, in order:

1. **Sharp impulse.** The price moves away from a recent local reference by ``sharp_bps``
   within ``sharp_window_ms``. The reference is the lowest mid in the rolling window for UP
   (highest for DOWN); this is a local measuring anchor, NOT a requirement for a market-wide
   reversal or trend change. A pullback during the impulse may not exceed
   ``impulse_pullback_fraction * sharp_bps`` (zero by default).
2. **Continuation.** Only after the sharp threshold has been reached, price must extend by an
   additional ``significant_bps`` in the same direction within ``continuation_window_ms``.
   During this second phase it may give back at most ``pullback_fraction * sharp_bps`` from its
   running peak.

Thresholds are ``max(multiplier * sigma, floor)`` with sigma measured from data before the
origin. UP and DOWN are scanned independently in every market regime: a prior trend or a
reversal is not required. If the impulse retraces too far before completing, that candidate is
discarded and scanning restarts from the pullback. If a completed impulse then fails continuation,
it is a *false breakout*: not a movement, and not neutral either.

Stored times: ``origin_ts`` (rolling local reference), ``onset_ts`` (first ``onset_bps`` of
departure), ``sharp_ts`` (sharp distance reached), ``confirmation_ts`` (additional continuation
reached = the movement is confirmed), ``peak_ts`` and ``end_ts``. For a rejected impulse, its
highest point can precede the eventual sharp-threshold recrossing. ``movement_start_ts`` is
the origin (default, the strictest: the model input then ends before the price has left at
all) or the onset crossing (``start_reference="onset"``). For candidates that were not
confirmed, the confirmation fields repeat the sharp crossing (nothing was confirmed).

After confirmation the movement is followed until the price gives back ``reversal_fraction``
of its gain, or ``max_duration_ms`` after the origin; the largest gain is ``peak_bps``. It is
"strong" if it reached the strong distance and "small" otherwise (metadata; the class is UP
either way). UP and DOWN candidates found independently that overlap in time are resolved by
keeping the one confirmed first; the snap-back of a false breakout (a move that only undoes
it) is suppressed too, a reversal that goes clearly past its origin is not.

Samples (``select_samples``): every kept movement yields UP/DOWN decisions that end strictly
before ``movement_start_ts``; NEUTRAL decisions come only from quiet periods and are spaced
apart. Future prices decide labels only; nothing here is ever a model input.
See docs/ml/IMPULSE_ONSET_LABELS.md.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

import numpy as np

from app.ml.config import ImpulseLabelConfig
from app.ml.labels import DOWN, NEUTRAL, NO_LABEL, UP, volatility_bps

METHOD = "impulse_onset"

# per-decision status of this method (rows are stored only for selected decisions)
OK, NOT_SELECTED = 0, 1
STATUS_NAMES = ("ok", "not_selected")

MOVEMENT, FALSE_BREAKOUT, OVERLAP_SUPPRESSED, INCOMPLETE = (
    "movement", "false_breakout", "overlap_suppressed", "incomplete",
)
OUTCOMES = (MOVEMENT, FALSE_BREAKOUT, OVERLAP_SUPPRESSED, INCOMPLETE)
SMALL, STRONG, NO_STRENGTH = 0, 1, -1
STRENGTH_NAMES = {SMALL: "small", STRONG: "strong"}


@dataclass
class Event:
    """One candidate movement; confirmed and completed false-breakout events can label samples."""

    direction: int  # +1 up, -1 down
    outcome: str
    movement_start_ts: int  # the origin, or the onset crossing when start_reference == "onset"
    origin_ts: int  # rolling local low (UP) / high (DOWN), not a trend reversal
    onset_ts: int
    sharp_ts: int
    confirmation_ts: int  # additional continuation reached; sharp crossing if not confirmed
    peak_ts: int
    end_ts: int
    origin_price: float
    onset_price: float
    sharp_price: float
    confirm_price: float
    peak_price: float
    sigma_bps: float
    onset_bps: float
    sharp_bps: float
    confirm_bps: float  # cumulative move from origin at confirmation
    strong_bps: float
    peak_bps: float
    strength: int
    duration_ms: int  # movement start -> peak

    @property
    def label(self) -> int:
        return UP if self.direction > 0 else DOWN

    @property
    def time_to_confirm_ms(self) -> int:
        return self.confirmation_ts - self.movement_start_ts


@dataclass
class Sample:
    """One labelled decision. ``event`` indexes the event list, -1 for NEUTRAL."""

    ts: int
    label: int
    event: int


# ------------------------------------------------------------------------------ thresholds


def thresholds(
    cfg: ImpulseLabelConfig, sigma: float, spread_bps: float
) -> tuple[float, float, float, float]:
    """Return onset, sharp-impulse, additional-continuation and strong distances in bps."""
    cost = cfg.cost_multiple * (cfg.round_trip_fee_bps + spread_bps)
    onset = max(cfg.onset_multiplier * sigma, cfg.onset_min_bps)
    sharp = max(cfg.sharp_multiplier * sigma, cfg.sharp_min_bps, onset)
    significant = max(cfg.significant_multiplier * sigma, cfg.significant_min_bps, cost)
    # Strength is measured as total excursion from the original reference, so it must
    # never sit below the minimum sharp-plus-continuation distance.
    strong = max(cfg.strong_multiplier * sigma, cfg.strong_min_bps, sharp + significant)
    return onset, sharp, significant, strong


# ------------------------------------------------------------------------------ detection


def _scan(
    ts: np.ndarray, px: np.ndarray, sgn: int, valid_end: int, cfg: ImpulseLabelConfig, sizes,
) -> list[Event]:
    """Candidates of ONE direction. ``sgn`` = +1 looks for rises, -1 for falls.

    ``sizes(origin_index)`` returns (sigma, onset, sharp, significant, strong) or None when
    the volatility history is too short to size the distances.
    """
    n = len(ts)
    key = sgn * px  # the origin is the minimum of this in both directions
    out: list[Event] = []
    window: deque[int] = deque()
    cache: dict[int, tuple | None] = {}
    floor = cfg.sharp_min_bps
    i = 0
    while i < n:
        while window and key[window[-1]] >= key[i]:
            window.pop()  # on ties the latest local reference survives
        window.append(i)
        while ts[window[0]] < ts[i] - cfg.sharp_window_ms:
            window.popleft()
        o = window[0]
        move = sgn * (px[i] - px[o]) / px[o] * 1e4
        if move < floor:  # cheapest possible test first: no distance can be below the floor
            i += 1
            continue
        if o not in cache:
            cache[o] = sizes(o)
        size = cache[o]
        if size is None or move < size[2]:
            i += 1
            continue
        ev, resume = _follow(ts, px, sgn, o, i, valid_end, cfg, *size)
        if ev is not None:
            out.append(ev)
        if resume is None:
            break
        window.clear()
        i = resume
    return out


def _follow(
    ts, px, sgn, o: int, s: int, valid_end: int, cfg, sigma, onset_bps, sharp_bps,
    significant_bps, strong_bps,
) -> tuple[Event | None, int | None]:
    """Step 2 and the follow-through for the candidate with origin index ``o`` whose sharp
    distance was reached at index ``s``. Returns (event, index to resume scanning from;
    None = stop scanning)."""
    n = len(ts)
    origin = px[o]

    def move(q: int) -> float:
        return sgn * (px[q] - origin) / origin * 1e4

    gain = sgn * (px[o : s + 1] - origin) / origin * 1e4
    # The scan can notice the sharp move a few updates late (an older, lower price may have
    # been the window's origin until it expired), so take the first moment it was covered.
    s = o + int(np.argmax(gain >= sharp_bps))
    gain = gain[: s - o + 1]
    j = o + int(np.argmax(gain >= onset_bps))  # first departure beyond the onset distance
    start = j if cfg.start_reference == "onset" else o

    def event(outcome, confirm_i, peak_i, end_ts, strength, peak_bps) -> Event:
        return Event(
            sgn, outcome, int(ts[start]), int(ts[o]), int(ts[j]), int(ts[s]), int(ts[confirm_i]),
            int(ts[peak_i]), int(end_ts), float(origin), float(px[j]), float(px[s]),
            float(px[confirm_i]), float(px[peak_i]), float(sigma), float(onset_bps),
            float(sharp_bps), float(move(confirm_i)), float(strong_bps), float(peak_bps),
            strength, int(ts[peak_i] - ts[start]),
        )

    # Step 1 must itself be clean: reject a meaningful retracement before the sharp
    # threshold is completed. This is deliberately stricter than the continuation phase.
    peak_i = o
    peak = float(gain[0])
    impulse_tolerance = cfg.impulse_pullback_fraction * sharp_bps
    for q in range(o + 1, s + 1):
        m = float(gain[q - o])
        if m > peak:
            peak_i, peak = q, m
        elif peak - m > impulse_tolerance:
            # The sharp impulse never completed cleanly. Drop this candidate entirely and
            # restart from the pullback point; a later clean acceleration may form a new one.
            return None, q

    # Step 2 must add a NEW move beyond the peak already achieved by the sharp impulse.
    # Merely reaching the old total-distance threshold during the impulse is not continuation.
    impulse_peak = peak
    continuation_target = impulse_peak + significant_bps
    tolerance = cfg.pullback_fraction * sharp_bps
    limit = int(ts[s]) + cfg.continuation_window_ms
    confirm_i = None
    for q in range(s + 1, n):
        if ts[q] > limit:  # out of time: the move stalled
            return event(FALSE_BREAKOUT, s, peak_i, limit, NO_STRENGTH, peak), q
        m = move(q)
        if m >= continuation_target:
            confirm_i = q
            break
        if m > peak:
            peak_i, peak = q, m
        elif peak - m > tolerance:  # pulled back too far: the move faded
            return event(FALSE_BREAKOUT, s, peak_i, int(ts[q]), NO_STRENGTH, peak), q
    if confirm_i is None:
        # the data ends first. Past the time limit the move did stall; before it, unknown.
        outcome = FALSE_BREAKOUT if limit <= valid_end else INCOMPLETE
        return event(outcome, s, peak_i, min(limit, valid_end), NO_STRENGTH, peak), None
    # confirmed: follow it to its end
    c = confirm_i
    cap = int(ts[o]) + cfg.max_duration_ms
    peak_i, peak = c, move(c)
    end_ts, resume = int(ts[n - 1]), None
    for q in range(c + 1, n):
        if ts[q] > cap:
            end_ts, resume = cap, q
            break
        m = move(q)
        if m > peak:
            peak_i, peak = q, m
        elif m <= peak * (1 - cfg.reversal_fraction):
            end_ts, resume = int(ts[q]), q
            break
    strength = STRONG if peak >= strong_bps else SMALL
    return event(MOVEMENT, c, peak_i, end_ts, strength, peak), resume


def _undoes(e: Event, b: Event) -> bool:
    """True if ``e`` is the failed breakout ``b`` undoing itself: opposite direction, and it
    does not travel beyond ``b``'s origin by at least ``b``'s sharp distance. A reversal that
    goes clearly past where the failed move began is a movement of its own."""
    if e.direction != -b.direction:
        return True
    beyond = -b.direction * (e.peak_price - b.origin_price) / b.origin_price * 1e4
    return beyond < b.sharp_bps


def _resolve_overlaps(events: list[Event]) -> None:
    """Keep the movement confirmed first; mark any movement overlapping a kept one.

    Extents are [movement_start_ts, peak_ts]; touching ends do not overlap (a reversal starts
    exactly where the previous movement peaked). A false breakout occupies
    [movement_start_ts, end_ts]; a movement that merely undoes it (``_undoes``) is suppressed
    too, because a failed breakout giving its move back is not an independent movement."""
    blockers = [e for e in events if e.outcome == FALSE_BREAKOUT]
    kept: list[Event] = []
    for e in sorted((e for e in events if e.outcome == MOVEMENT),
                    key=lambda e: (e.confirmation_ts, e.movement_start_ts, -e.direction)):
        clash = any(e.movement_start_ts < k.peak_ts and k.movement_start_ts < e.peak_ts for k in kept)
        clash = clash or any(
            e.movement_start_ts < b.end_ts and b.movement_start_ts < e.peak_ts and _undoes(e, b)
            for b in blockers)
        if clash:
            e.outcome = OVERLAP_SUPPRESSED
            e.strength = NO_STRENGTH
        else:
            kept.append(e)


def detect_events(
    path_ts: np.ndarray,
    path_mid: np.ndarray,
    obs_ts: np.ndarray,
    obs_spread_bps: np.ndarray,
    segment_start: int,
    valid_end: int,
    cfg: ImpulseLabelConfig,
) -> list[Event]:
    """All candidate movements of one segment, with outcomes, sorted by movement start.

    ``path_*`` are every mid update (already cut at ``valid_end``); ``obs_*`` are the decision
    grid and its spread, used only for the optional cost floor."""
    path_ts = np.asarray(path_ts, np.int64)
    path_mid = np.asarray(path_mid, np.float64)
    if len(path_ts) < 2:
        return []

    def sizes(o: int):
        t = int(path_ts[o])
        sigma = volatility_bps(path_ts, path_mid, t, cfg.vol_scale_ms, segment_start, cfg)
        if sigma is None:
            return None
        spread = 0.0
        if cfg.cost_multiple > 0 and len(obs_ts):
            k = max(0, int(np.searchsorted(obs_ts, t, side="right")) - 1)
            spread = float(obs_spread_bps[k])
        return (sigma, *thresholds(cfg, sigma, spread))

    events = [e for sgn in (1, -1) for e in _scan(path_ts, path_mid, sgn, valid_end, cfg, sizes)]
    _resolve_overlaps(events)
    events.sort(key=lambda e: (e.movement_start_ts, -e.direction))
    return events


# ------------------------------------------------------------------------------ samples


def _zones(events: list[Event], cfg: ImpulseLabelConfig) -> np.ndarray:
    """Merged [lo, hi] time intervals in which a decision must NOT be called neutral: the
    run-up to every candidate (a neutral decision promises no movement soon), the candidate
    itself, and a cooldown after it. Includes false breakouts and suppressed movements: they
    are not clean movement and not clean quiet either."""
    spans = []
    for e in events:
        spans.append((e.movement_start_ts - cfg.neutral_horizon_ms, e.end_ts + cfg.neutral_cooldown_ms))
    spans.sort()
    merged: list[list[int]] = []
    for lo, hi in spans:
        if merged and lo <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    return np.asarray(merged, np.int64).reshape(-1, 2)


def select_samples(
    obs_ts: np.ndarray,
    events: list[Event],
    segment_start: int,
    valid_end: int,
    cfg: ImpulseLabelConfig,
) -> list[Sample]:
    """Labelled decisions of one segment, chronological.

    UP/DOWN: for each confirmed movement or completed false-breakout candidate,
    ``event_samples`` decisions at or before ``movement_start_ts - onset_lead_ms`` (so the model
    input always ends strictly before the candidate starts). NEUTRAL: decisions outside every
    zone, with enough history and a fully known quiet future, at least ``neutral_spacing_ms``
    apart."""
    obs_ts = np.asarray(obs_ts, np.int64)
    samples: dict[int, Sample] = {}
    for k, e in enumerate(events):
        # Only these two completed outcomes represent eligible directional candidates.
        # Keep the original outcome untouched for diagnostics; INCOMPLETE and
        # OVERLAP_SUPPRESSED remain excluded.
        if e.outcome not in (MOVEMENT, FALSE_BREAKOUT):
            continue
        for m in range(cfg.event_samples):
            target = e.movement_start_ts - cfg.onset_lead_ms - m * cfg.event_sample_spacing_ms
            i = int(np.searchsorted(obs_ts, target, side="right")) - 1
            if i >= 0:
                samples.setdefault(int(obs_ts[i]), Sample(int(obs_ts[i]), e.label, k))
    zones = _zones(events, cfg)
    eligible = (obs_ts - cfg.vol_lookback_ms >= segment_start) & (
        obs_ts + cfg.neutral_horizon_ms <= valid_end)
    if len(zones):
        at = np.searchsorted(zones[:, 0], obs_ts, side="right") - 1
        inside = (at >= 0) & (obs_ts <= zones[np.maximum(at, 0), 1])
        eligible &= ~inside
    last = None
    for t in obs_ts[eligible]:
        t = int(t)
        if t in samples:
            continue
        if last is None or t - last >= cfg.neutral_spacing_ms:
            samples[t] = Sample(t, NEUTRAL, -1)
            last = t
    return [samples[t] for t in sorted(samples)]


def label_segment(
    obs_ts: np.ndarray,
    obs_spread_bps: np.ndarray,
    path_ts: np.ndarray,
    path_mid: np.ndarray,
    segment_start: int,
    valid_end: int,
    cfg: ImpulseLabelConfig,
) -> tuple[list[Event], list[Sample]]:
    """Events and labelled decisions of one segment. Arrays are time-sorted."""
    keep = np.asarray(path_ts) <= valid_end  # nothing after the last trusted instant, ever
    events = detect_events(
        np.asarray(path_ts)[keep], np.asarray(path_mid)[keep], obs_ts, obs_spread_bps,
        segment_start, valid_end, cfg,
    )
    return events, select_samples(obs_ts, events, segment_start, valid_end, cfg)


__all__ = [
    "DOWN", "NEUTRAL", "NO_LABEL", "UP", "Event", "Sample", "detect_events", "label_segment",
    "select_samples", "thresholds",
]
