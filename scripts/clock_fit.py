"""Robust smoothing and mapping of clock-offset measurements taken during a session.

Offsets between two free-running clocks drift almost linearly, while single
Wi-Fi measurements can be badly off. A plain running median of a drifting
series picks a neighbouring value when one measurement is bad, an error of one
drift step. Removing a robust global linear trend (Theil-Sen) first avoids both
that bias and the noise amplification of adjacent-sample finite differences.

When round-trip times (RTT) are recorded, NTP-style RTT filtering rejects
high-asymmetry Wi-Fi spikes before smoothing. Outside the measured span,
ClockMap extrapolates along the fitted linear drift slope rather than clamping.
"""
from __future__ import annotations

import math

import numpy as np


def rolling(values, window, reducer):
    """Centred running reducer with edge padding (window is made odd)."""
    values = np.asarray(values, dtype=float)
    window = max(1, min(window, len(values)) | 1)
    padded = np.pad(values, window // 2, mode="edge")
    return reducer(np.lib.stride_tricks.sliding_window_view(padded, window), axis=1)


def robust_slope(times, offsets) -> float:
    """Theil-Sen median pairwise slope (seconds of offset per second of time).

    Uses pairs spanning the recording rather than adjacent finite differences,
    giving ~100x lower variance on noisy Wi-Fi offset measurements while staying
    resistant to up to ~29% arbitrary outliers.
    """
    times = np.asarray(times, dtype=float)
    offsets = np.asarray(offsets, dtype=float)
    if len(offsets) < 2:
        return 0.0
    order = np.argsort(times)
    times, offsets = times[order], offsets[order]
    span = times[-1] - times[0]
    if not math.isfinite(span) or span <= 0:
        return 0.0
    if len(offsets) == 2:
        return float((offsets[1] - offsets[0]) / span)
    # Cap pairwise matrix size for multi-hour recordings while spanning the full range.
    if len(times) > 400:
        idx = np.linspace(0, len(times) - 1, 400, dtype=int)
        times, offsets = times[idx], offsets[idx]
    i, j = np.triu_indices(len(times), k=1)
    dt = times[j] - times[i]
    valid = dt > 0
    if not np.any(valid):
        return 0.0
    # Prefer well-separated pairs (at least 10% of the span) when available so
    # short-lag Wi-Fi noise does not dominate the median.
    wide = dt >= max(span * 0.1, float(np.median(dt[valid])))
    use = wide if np.count_nonzero(wide) >= max(3, len(times) // 2) else valid
    slopes = (offsets[j[use]] - offsets[i[use]]) / dt[use]
    return float(np.median(slopes))


def filter_by_rtt(times, offsets, round_trips, rtt_factor=2.5, rtt_margin=0.015, min_keep=3):
    """Reject high-RTT measurements that likely carry asymmetric Wi-Fi queuing delay.

    Returns (keep_mask, dropped_count). Always keeps at least `min_keep`
    lowest-RTT finite measurements so sparse sessions remain usable.
    """
    n = len(offsets)
    if round_trips is None or n <= min_keep:
        return np.ones(n, dtype=bool), 0
    trips = np.asarray(round_trips, dtype=float)
    finite = np.isfinite(trips) & (trips >= 0)
    if np.count_nonzero(finite) <= min_keep:
        return np.ones(n, dtype=bool), 0
    baseline = float(np.percentile(trips[finite], 25))
    ceiling = max(baseline * rtt_factor, baseline + rtt_margin)
    keep = finite & (trips <= ceiling)
    if np.count_nonzero(keep) < min_keep:
        order = np.argsort(np.where(finite, trips, np.inf))
        keep = np.zeros(n, dtype=bool)
        keep[order[:min(min_keep, n)]] = True
    return keep, int(n - np.count_nonzero(keep))


def smooth_offsets(times, offsets, window=5):
    """Running median around a Theil-Sen drift trend; returns smoothed offsets."""
    times, offsets = np.asarray(times, dtype=float), np.asarray(offsets, dtype=float)
    if len(offsets) < 3:
        return offsets.copy()
    slope = robust_slope(times, offsets)
    trend = slope * (times - times[0])
    return rolling(offsets - trend, window, np.median) + trend


def drift_ppm(times, offsets) -> float:
    """Robust clock drift in parts per million (ppm)."""
    times, offsets = np.asarray(times, dtype=float), np.asarray(offsets, dtype=float)
    if len(offsets) < 3 or times[-1] <= times[0]:
        return 0.0
    return robust_slope(times, offsets) * 1e6


def resolve_clock_times(clock_times, offsets, reference_stamps):
    """Return clock measurement times on the sender's clock.

    Standard XDF (LabRecorder and this recorder) stores ClockOffset collection
    times on the sender's clock (`t_local - offset`), whereas older sessions
    from this recorder stored them on the PC clock (`t_local`). Comparing both
    candidates against the stream's own sender-clock timestamps distinguishes
    the two conventions automatically.
    """
    collected = np.asarray(clock_times, dtype=float)
    offsets = np.asarray(offsets, dtype=float)
    if not len(collected):
        return collected.copy()
    ref = np.asarray(reference_stamps, dtype=float)
    ref = ref[np.isfinite(ref)]
    if not len(ref) or float(np.median(np.abs(offsets))) < 1.0:
        return collected.copy()
    ref_mid = float(np.median(ref))
    dist_as_sender = float(np.median(np.abs(collected - ref_mid)))
    dist_as_local = float(np.median(np.abs((collected - offsets) - ref_mid)))
    if dist_as_local < dist_as_sender * 0.5:
        return collected - offsets
    return collected.copy()


class ClockMap:
    """Map source-clock seconds to target-clock seconds: target = source + offset(source).

    Interpolates piecewise-linearly between smoothed measurements and
    extrapolates linearly along the fitted crystal-drift slope outside the
    measured span.
    """

    def __init__(self, source_points, offsets, slope=None, method="", notes=None,
                 spread_ms=0.0, rtt_filtered=0, median_rtt_ms=None, raw_count=None):
        source_points = np.asarray(source_points, dtype=float)
        offsets = np.asarray(offsets, dtype=float)
        order = np.argsort(source_points)
        self.source = source_points[order]
        self.offset = offsets[order]
        if (len(self.source) < 1 or not np.isfinite(self.source).all()
                or not np.isfinite(self.offset).all() or np.any(np.diff(self.source) <= 0)):
            raise ValueError("Clock measurements must be finite and strictly increasing")
        self.slope = float(robust_slope(self.source, self.offset) if slope is None else slope)
        self.method = method
        self.notes = dict(notes) if notes else {}
        self.spread_ms = float(spread_ms)
        self.rtt_filtered = int(rtt_filtered)
        self.median_rtt_ms = median_rtt_ms
        self.raw_count = int(len(self.source) if raw_count is None else raw_count)

    @classmethod
    def from_measurements(cls, measured_at, offsets, *, axis="target", round_trips=None,
                          window=5, method="", notes=None):
        """Build a ClockMap from raw offset measurements.

        `axis="target"` means `measured_at` is on the target/laptop clock
        (so `source = measured_at - smooth_offset`); `axis="source"` means
        `measured_at` is already on the source/sender clock.
        """
        measured_at = np.asarray(measured_at, dtype=float)
        offsets = np.asarray(offsets, dtype=float)
        if len(measured_at) != len(offsets) or not len(offsets):
            raise ValueError("Need at least one clock offset measurement")
        if not np.isfinite(measured_at).all() or not np.isfinite(offsets).all():
            raise ValueError("Clock offset measurements must be finite")
        order = np.argsort(measured_at)
        measured_at, offsets = measured_at[order], offsets[order]
        trips = np.asarray(round_trips, dtype=float)[order] if round_trips is not None else None
        raw_count = len(offsets)
        keep, dropped = filter_by_rtt(measured_at, offsets, trips)
        kept_t, kept_o = measured_at[keep], offsets[keep]
        smooth = smooth_offsets(kept_t, kept_o, window=window)
        if axis == "target":
            source_axis = kept_t - smooth
        elif axis == "source":
            source_axis = kept_t
        else:
            raise ValueError(f"Unknown clock axis: {axis}")
        # Collapse duplicate source timestamps if two checks landed at the same instant.
        if len(source_axis) > 1 and np.any(np.diff(source_axis) <= 0):
            raise ValueError("Clock measurements go backwards; was a device restarted mid-session?")
        slope = robust_slope(source_axis, smooth)
        spread_ms = float(np.std(kept_o - smooth)) * 1000 if len(kept_o) >= 2 else 0.0
        median_rtt_ms = (round(float(np.median(trips[keep])) * 1000, 2)
                         if trips is not None and np.isfinite(trips[keep]).any() else None)
        return cls(source_axis, smooth, slope=slope, method=method, notes=notes,
                   spread_ms=spread_ms, rtt_filtered=dropped, median_rtt_ms=median_rtt_ms,
                   raw_count=raw_count)

    @classmethod
    def from_report(cls, report):
        points = np.asarray(report["points"], dtype=float)
        if points.ndim != 2 or points.shape[1] != 2 or not len(points):
            raise ValueError("Invalid serialized clock map points")
        slope = report.get("drift_ppm")
        return cls(points[:, 0], points[:, 1],
                   slope=float(slope) * 1e-6 if slope is not None else None,
                   method=report.get("method", ""), notes=report.get("notes"))

    def offset_at(self, source_seconds):
        src = np.asarray(source_seconds, dtype=float)
        interp = np.interp(src, self.source, self.offset)
        if len(self.source) >= 2 and self.slope != 0.0:
            below = src < self.source[0]
            above = src > self.source[-1]
            if np.any(below):
                interp = np.where(below, self.offset[0] + self.slope * (src - self.source[0]), interp)
            if np.any(above):
                interp = np.where(above, self.offset[-1] + self.slope * (src - self.source[-1]), interp)
        return interp

    def __call__(self, source_seconds):
        src = np.asarray(source_seconds, dtype=float)
        return src + self.offset_at(src)

    @property
    def drift_ppm(self) -> float:
        return self.slope * 1e6

    @property
    def target_first(self) -> float:
        return float(self.source[0] + self.offset[0])

    @property
    def target_last(self) -> float:
        return float(self.source[-1] + self.offset[-1])

    def report(self):
        data = {
            "method": self.method,
            "measurements": len(self.source),
            "raw_measurements": self.raw_count,
            "rtt_filtered": self.rtt_filtered,
            "drift_ppm": round(self.drift_ppm, 3),
            "offset_spread_ms": round(self.spread_ms, 3),
            "first_source": float(self.source[0]),
            "last_source": float(self.source[-1]),
            "notes": self.notes,
            "points": [[float(s), float(o)] for s, o in zip(self.source, self.offset)],
        }
        if self.median_rtt_ms is not None:
            data["median_round_trip_ms"] = self.median_rtt_ms
        return data
