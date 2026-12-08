"""Impulse-start events: where a run of UP or DOWN decisions begins.

This is NOT new detection logic. It re-uses the "episode" idea the label explorer's
Find buttons already use: a decision is an impulse start when it carries an UP (or DOWN)
label and the decision one cadence step earlier did not carry that same label. Nothing
here changes or recomputes a label; it only reads the stored ones.

Kept out of ``labels.py`` on purpose: that file's fingerprint is part of every label id,
so editing it would orphan all labels already stored.
"""

from __future__ import annotations

import numpy as np

from app.ml.labels import DOWN, UP

DIRECTIONS = {UP: "UP", DOWN: "DOWN"}


def start_mask(ts: np.ndarray, label: np.ndarray, cadence_ms: int, kind: int) -> np.ndarray:
    """True where ``label == kind`` and the previous decision (one cadence earlier) did not.

    ``ts`` must be ascending. A gap in time breaks a run, exactly as in ``label_view.find``.
    """
    ts = np.asarray(ts, np.int64)
    mask = np.asarray(label) == kind
    previous = np.zeros(len(mask), np.bool_)
    if len(mask) > 1:
        previous[1:] = mask[:-1] & (np.diff(ts) == cadence_ms)
    return mask & ~previous


def impulse_start_code(ts: np.ndarray, label: np.ndarray, cadence_ms: int) -> np.ndarray:
    """int8 per decision: 0 = not a start, 1 = UP impulse start, -1 = DOWN impulse start."""
    out = np.zeros(len(ts), np.int8)
    out[start_mask(ts, label, cadence_ms, UP)] = 1
    out[start_mask(ts, label, cadence_ms, DOWN)] = -1
    return out
