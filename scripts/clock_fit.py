"""Robust smoothing of clock-offset measurements taken during a session.

Offsets between two free-running clocks drift almost linearly, while single
Wi-Fi measurements can be badly off. A plain running median of a drifting
series picks a neighbouring value when one measurement is bad, an error of one
drift step. Removing a robust linear trend first avoids that bias.
"""
from __future__ import annotations

import numpy as np


def rolling(values, window, reducer):
    """Centred running reducer with edge padding (window is made odd)."""
    values = np.asarray(values, dtype=float)
    window = max(1, min(window, len(values)) | 1)
    padded = np.pad(values, window // 2, mode="edge")
    return reducer(np.lib.stride_tricks.sliding_window_view(padded, window), axis=1)


def smooth_offsets(times, offsets, window=5):
    """Running median around a median-slope trend; returns smoothed offsets."""
    times, offsets = np.asarray(times, dtype=float), np.asarray(offsets, dtype=float)
    if len(offsets) < 3:
        return offsets.copy()
    steps = np.diff(times)
    slope = float(np.median(np.diff(offsets)[steps > 0] / steps[steps > 0])) if np.any(steps > 0) else 0.
    trend = slope * (times - times[0])
    return rolling(offsets - trend, window, np.median) + trend


def drift_ppm(times, offsets):
    times, offsets = np.asarray(times, dtype=float), np.asarray(offsets, dtype=float)
    if len(offsets) < 3 or times[-1] <= times[0]:
        return 0.
    return float(np.polyfit(times - times[0], offsets, 1)[0]) * 1e6
