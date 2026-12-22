"""Render recorded LSL signals on the combined video's PC LSL timeline.

Display transformations never modify XDF samples. New sessions store clock
measurement collection times on the sender's clock (matching LabRecorder/pyxdf),
and legacy sessions recorded on the PC clock are auto-detected transparently.
"""
from __future__ import annotations

import json

import cv2
import numpy as np
from clock_fit import ClockMap, resolve_clock_times
from session_layout import calibration_path, raw_file, session_root
from video_sync import anchor_clock_times, apply_calibration_model, read_frame_times


def first(info, key, default=""):
    value = info.get(key)
    return value[0] if isinstance(value, list) and value and value[0] is not None else default


def channel_metadata(info):
    desc = first(info, "desc", {})
    channels = first(desc, "channels", {}) if isinstance(desc, dict) else {}
    return channels.get("channel", []) if isinstance(channels, dict) else []


def pc_timestamps(stream):
    stamps = np.asarray(stream["time_stamps"], dtype=float)
    collected = np.asarray(stream.get("clock_times", []), dtype=float)
    offsets = np.asarray(stream.get("clock_values", []), dtype=float)
    if not len(offsets):
        return stamps.copy(), "No clock offsets recorded; original timestamps"
    if len(collected) != len(offsets) or not np.isfinite(collected).all() or not np.isfinite(offsets).all():
        raise ValueError("Invalid recorded LSL clock offsets")
    remote = resolve_clock_times(collected, offsets, stamps)
    if np.any(np.diff(remote) <= 0):
        raise ValueError("Clock reset or unordered clock measurements; automatic display mapping unavailable")
    clock_map = ClockMap(remote, offsets)
    return clock_map(stamps), "Recorded LSL clock offsets; no additional device-delay adjustment"


def neon_gaze_times(root, manifest, stream):
    """Map gaze's phone clock using scene flash anchors (and Neon_ClockOffset drift if calibrated)."""
    metadata = channel_metadata(stream["info"])
    labels = [first(c, "label") for c in metadata]
    if "source_unix_seconds" not in labels or not (calibration_path(root)).exists():
        return None
    scene = next((v for v in manifest.get("videos", []) if v["name"] == "Neon_Scene" and v.get("frames")), None)
    if scene is None:
        return None
    calibration = json.loads((calibration_path(root)).read_text(encoding="utf-8"))
    entry = calibration.get("videos", {}).get(scene["file"])
    if entry is None:
        return None
    model = entry.get("model", "piecewise")
    source = np.asarray(stream["time_series"], dtype=float)[:, labels.index("source_unix_seconds")]
    if not np.isfinite(source).all() or np.any(np.diff(source) < 0):
        raise ValueError("Invalid Neon gaze source timestamps")
    if model == "clock_only" and entry.get("clock") == "neon_phone_clock":
        clock_map = ClockMap.from_report(entry["phone_clock"])
        return clock_map(source)
    _, rows = read_frame_times(raw_file(root, scene["frame_times"]), scene.get("frames"))
    anchors = sorted(entry.get("anchors", []), key=lambda a: a["frame_index"])
    if len(anchors) < 2:
        raise ValueError("Neon scene calibration needs at least two anchors")
    phone_frames = np.array([float(row.get("source_unix_seconds") or "nan") for row in rows])
    if not np.isfinite(phone_frames).all() or np.any(np.diff(phone_frames) <= 0):
        raise ValueError("Invalid Neon scene source timestamps")
    references = np.array([a["reference_lsl"] for a in anchors], dtype=float)
    if entry.get("clock") == "neon_phone_clock":
        clock_map = ClockMap.from_report(entry["phone_clock"])
        frame_clock = clock_map(phone_frames)
        observed = anchor_clock_times(frame_clock, anchors)
        if (not np.isfinite(observed).all() or not np.isfinite(references).all()
                or np.any(np.diff(observed) <= 0) or np.any(np.diff(references) <= 0)):
            raise ValueError("Invalid Neon source-clock calibration anchors")
        gaze_clock = clock_map(source)
        return apply_calibration_model(gaze_clock, anchors, observed, references, model)
    phone = anchor_clock_times(phone_frames - phone_frames[0], anchors)
    if (not np.isfinite(phone).all() or not np.isfinite(references).all()
            or np.any(np.diff(phone) <= 0) or np.any(np.diff(references) <= 0)):
        raise ValueError("Invalid Neon source-clock calibration anchors")
    relative_phone = phone - phone[0]
    relative_source = (source - phone_frames[0]) - phone[0]
    return apply_calibration_model(relative_source, anchors, relative_phone, references, model)


class Signal:
    def __init__(self, stream, kind, times, timing):
        info = stream["info"]
        self.name = first(info, "name", kind)
        self.sid = info["stream_id"]
        self.kind, self.timing = kind, timing
        self.times = np.asarray(times, dtype=float)
        values = np.asarray(stream["time_series"], dtype=float)
        limit = {"EEG": 8, "Accelerometer": 3, "Gaze": 2}[kind]
        self.values = values[:, :limit].copy()
        self.total_channels = values.shape[1]
        if not len(times) or not np.isfinite(times).all() or np.any(np.diff(times) < -1):
            raise ValueError(f"{self.name}: missing sample times or a clock reset")
        metadata = channel_metadata(info)
        defaults = [f"CH{i+1}" for i in range(limit)] if kind == "EEG" else ["X", "Y", "Z"]
        self.labels = [first(metadata[i], "label", defaults[i]) if i < len(metadata) else defaults[i]
                       for i in range(self.values.shape[1])]
        self.units = [first(metadata[i], "unit") if i < len(metadata) else "" for i in range(self.values.shape[1])]
        if kind == "Gaze":
            worn = next((i for i, ch in enumerate(metadata) if first(ch, "label") == "worn"), None)
            if worn is not None:
                self.values[~(values[:, worn] > 0)] = np.nan
        # OpenBCI GUI's per-chunk timestamps can overlap by a few milliseconds.
        # Draw in timestamp order, retaining original sample indices for audit.
        self.source_indices = np.argsort(self.times, kind="stable")
        self.times = self.times[self.source_indices]
        self.values = self.values[self.source_indices]
        delta = np.diff(self.times)
        positive = delta[delta > 0]
        period = float(np.median(positive)) if len(positive) else .02
        self.gap = max(.1, 5*period)
        self.stale = max(.25, 3*period)

    def latest(self, stamp):
        index = int(np.searchsorted(self.times, stamp, side="right"))-1
        if index < 0 or stamp-self.times[index] > self.stale or not np.isfinite(self.values[index]).any():
            return -1
        return index

    def report(self):
        return {"stream_id": self.sid, "name": self.name, "timing": self.timing,
                "displayed_channels": self.labels, "source_channel_count": self.total_channels,
                "units": self.units, "stale_after_seconds": self.stale,
                "samples_reordered_for_display": int(np.sum(self.source_indices != np.arange(len(self.times))))}


class LslPanel:
    kinds = ("EEG", "Accelerometer", "Gaze")
    label = "LSL data"

    def __init__(self, signals, window=4., warnings=None, marker_times=None):
        self.signals, self.window = signals, window
        self.warnings = warnings or []
        self.marker_times = np.sort(np.asarray(marker_times if marker_times is not None else [], dtype=float))
        self.source_file = "streams.xdf"

    @classmethod
    def load(cls, root, manifest, window=4.):
        root = session_root(root)
        if not (raw_file(root, "streams.xdf")).exists():
            return None
        import pyxdf
        streams, _ = pyxdf.load_xdf(str(raw_file(root, "streams.xdf")), synchronize_clocks=False, dejitter_timestamps=False)
        candidates = {kind: [] for kind in cls.kinds}
        warnings = []
        marker_times = []
        for stream in streams:
            info = stream["info"]
            kind = first(info, "type").lower()
            name = first(info, "name")
            values = stream["time_series"]
            if (isinstance(values, list) or first(info, "channel_format") == "string"
                    or kind in ("marker", "markers", "event", "events")):
                try:
                    times, _ = pc_timestamps(stream)
                    if not np.isfinite(times).all():
                        raise ValueError("Invalid event timestamps")
                    marker_times.extend(times)
                except (ValueError, IndexError, KeyError) as exc:
                    warnings.append(f"{name}: {exc}")
                continue
            if not isinstance(values, np.ndarray) or values.ndim != 2 or not len(values) or not values.shape[1]:
                continue
            if kind == "eeg" or name in ("EEGRaw", "Cyton_EEG"):
                group = "EEG"
            elif kind in ("acc", "accel", "accelerometer") or name in ("Accelerometer", "Cyton_Accel"):
                group = "Accelerometer"
            elif kind == "gaze" and values.shape[1] >= 2:
                group = "Gaze"
            else:
                continue
            try:
                times, timing = pc_timestamps(stream)
                mapped = neon_gaze_times(root, manifest, stream) if name == "Neon_Gaze" else None
                if mapped is not None:
                    times = mapped
                    timing = "Neon phone timestamps mapped through scene flash anchors; display only"
                signal = Signal(stream, group, times, timing)
                # Prefer raw/direct EEG and scene-mapped Neon gaze. Otherwise
                # prefer native remote LSL gaze over PC-arrival gaze duplicates.
                priority = (3 if mapped is not None else 2 if name in ("Cyton_EEG", "EEGRaw", "Cyton_Accel")
                            or (group == "Gaze" and name != "Neon_Gaze") else 1)
                candidates[group].append((priority, len(times), signal))
            except (ValueError, IndexError, KeyError) as exc:
                warnings.append(f"{name}: {exc}")
        signals = {kind: max(items, key=lambda item: item[:2])[2] for kind, items in candidates.items() if items}
        if not signals and not warnings and not marker_times:
            return None
        for warning in warnings:
            print("LSL data panel: " + warning, flush=True)
        panel = cls(signals, window, warnings, marker_times)
        panel.source_file = raw_file(root, "streams.xdf").relative_to(root).as_posix()
        return panel

    def report(self):
        return {"file": self.source_file, "history_seconds": self.window,
                "event_marker_count": len(self.marker_times),
                "streams": {kind: signal.report() for kind, signal in self.signals.items()},
                "missing": [kind for kind in self.kinds if kind not in self.signals], "warnings": self.warnings,
                "display": "Scrolling raw values, centered per channel with window-relative amplitude scales; no filtering",
                "scope": "Display only; XDF unchanged. EEG/accelerometer exposure alignment is not flash-validated."}

    def columns(self):
        return [f"LSL_{kind}_{field}" for kind in self.kinds
                for field in ("stream_id", "sample_index", "sample_lsl_timestamp")]

    def mapping(self, stamp):
        result = []
        for kind in self.kinds:
            signal = self.signals.get(kind)
            index = signal.latest(stamp) if signal else -1
            result.extend([signal.sid if signal else "", int(signal.source_indices[index]) if index >= 0 else -1,
                           float(signal.times[index]) if index >= 0 else ""])
        return result

    def render(self, width, height, stamp, start):
        # Render a readable native-resolution panel, then shrink only if needed.
        width, height = max(width, 640), max(height, 480)
        image = np.full((height, width, 3), 255, np.uint8)
        def text(value, x, y, color=(0, 0, 0), scale=.43):
            cv2.putText(image, value, (x, y), cv2.FONT_HERSHEY_SIMPLEX, scale, color, 1, cv2.LINE_AA)
        text(f"Time: {stamp-start:.2f} s", 12, 23, scale=.55)
        text(f"{self.window:g}-second window, centered traces, per-channel scale", 12, 44, scale=.38)
        top, usable = 52, height-82
        heights = [int(usable*.52), int(usable*.26)]
        heights.append(usable-sum(heights))
        left, right = 110, width-125
        marker_lo = np.searchsorted(self.marker_times, stamp-self.window, side="left")
        marker_hi = np.searchsorted(self.marker_times, stamp, side="right")
        marker_x = np.unique(np.rint(left+(self.marker_times[marker_lo:marker_hi]
                                          -(stamp-self.window))/self.window*(right-left)).astype(int))
        plot_bands = []
        for kind, band in zip(self.kinds, heights):
            signal = self.signals.get(kind)
            plot_bands.append((top+25, top+band-3))
            cv2.line(image, (10, top), (width-10, top), (0, 0, 0), 1)
            text(kind, 12, top+18, scale=.44)
            if signal is None:
                text("Not recorded", 16, top+44)
                top += band
                continue
            lo = int(np.searchsorted(signal.times, stamp-self.window, side="left"))
            hi = int(np.searchsorted(signal.times, stamp, side="right"))
            times = signal.times[lo:hi]
            values = signal.values[lo:hi]
            latest = signal.latest(stamp)
            if latest < 0:
                text("No recent valid samples", width-210, top+18, scale=.38)
            lane = (band-30)/signal.values.shape[1]
            for ch in range(signal.values.shape[1]):
                center = round(top+29+(ch+.5)*lane)
                color = (0, 0, 0)
                text(signal.labels[ch][:13], 12, center+4, color, .36)
                finite = np.isfinite(values[:, ch])
                if finite.any():
                    baseline = float(np.median(values[finite, ch]))
                    scale = max(float(np.percentile(np.abs(values[finite, ch]-baseline), 98)), 1e-6)
                    x = left+(times-(stamp-self.window))/self.window*(right-left)
                    y = center-np.clip((values[:, ch]-baseline)/scale, -1, 1)*lane*.39
                    valid = np.flatnonzero(finite)
                    breaks = np.flatnonzero((np.diff(valid) > 1) | (np.diff(times[valid]) > signal.gap))+1
                    for segment in np.split(valid, breaks):
                        points = np.column_stack([x[segment], y[segment]]).astype(np.int32)
                        if len(points) > 1:
                            cv2.polylines(image, [points], False, color, 1, cv2.LINE_AA)
                    text(f"+/-{scale:.2g} {signal.units[ch]}"[:24], right+8, center+4, scale=.32)
            cv2.line(image, (right, top+25), (right, top+band-3), (0, 0, 0), 1)
            top += band
        # Draw last so events remain visible over traces and at the current-time edge.
        for x in marker_x:
            for y1, y2 in plot_bands:
                cv2.line(image, (int(x), y1), (int(x), y2), (0, 0, 255), 2)
        text(f"-{self.window:g} s", left, height-10, scale=.37)
        text("0 s", right, height-10, scale=.37)
        return image
