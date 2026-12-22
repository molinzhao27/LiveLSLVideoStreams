"""One entry point for four GoPros, Neon, Cyton, LSL and local recording.

Run: python scripts/record_session.py --view
Demo: python scripts/record_session.py --simulate --view --duration 15
See docs/SESSION_README.md for setup, output files and timestamp semantics.
"""
from __future__ import annotations

import argparse
import csv
import ctypes
import importlib
import json
import math
import queue
import re
import signal
import sys
import tempfile
import threading
import time
import traceback
from collections import deque
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

import numpy as np
from neon_connection import DEFAULT_CONFIG, connect_neon, connection_settings
from node_client import (
    DEFAULT_NODES_CONFIG,
    NodeClient,
    NodeConflict,
    load_nodes,
    measure_offset,
)
from pylsl import StreamInfo, StreamInlet, StreamOutlet, local_clock, resolve_streams
from pylsl.util import TimeoutError as LslTimeoutError
from session_layout import PACKAGE_ROOT, calibration_path
from session_lock import session_lock
from xdf_writer import XdfWriter


def safe_name(value):
    return re.sub(r"[^\w.-]+", "_", value).strip("._") or "session"


def gaze_on_scene(frame, source_unix, source_size, gaze_samples, max_gap=.1):
    """Draw only a valid gaze point matched on the phone's clock (BGR image)."""
    import cv2
    # One array for the whole history: this runs per scene frame for ~200 Hz gaze.
    candidates = np.array([v[:4] for _, v in gaze_samples if len(v) >= 4], dtype=float).reshape(-1, 4)
    candidates = candidates[np.isfinite(candidates[:, 3])]
    if not len(candidates) or not np.isfinite(source_unix):
        return frame
    gaze = candidates[np.argmin(np.abs(candidates[:, 3] - source_unix))]
    # Select closest first: never substitute an older worn/valid point.
    if abs(gaze[3] - source_unix) > max_gap or not np.isfinite(gaze[:3]).all() or gaze[2] <= 0:
        return frame
    width, height = source_size
    if not (0 <= gaze[0] < width and 0 <= gaze[1] < height):
        return frame
    center = (round(gaze[0] * frame.shape[1] / width),
              round(gaze[1] * frame.shape[0] / height))
    annotated = frame.copy()
    scale = frame.shape[1] / 640
    cv2.circle(annotated, center, max(12, round(12*scale)), (0, 0, 255),
               max(2, round(2*scale)), cv2.LINE_AA)
    return annotated


def cyton_channel_groups(description):
    """Expose physical row groups once; ECG/EMG/EOG are aliases of EEG rows."""
    specs = [
        ("eeg_channels", "EEG", "EEG", "uV"),
        ("accel_channels", "Accel", "Accelerometer", "g"),
        ("analog_channels", "Analog", "Analog", ""),
        ("other_channels", "Other", "Auxiliary", ""),
        ("package_num_channel", "Package", "Counter", "count"),
        ("timestamp_channel", "Timestamp", "Timestamp", "s"),
        ("marker_channel", "Markers", "Markers", ""),
    ]
    groups = []
    for key, suffix, kind, unit in specs:
        value = description.get(key)
        indices = [value] if isinstance(value, int) else value
        if indices:
            labels = ([f"EEG{i+1}" for i in range(len(indices))] if suffix == "EEG" else
                      ["X", "Y", "Z"] if suffix == "Accel" and len(indices) == 3 else
                      [f"{suffix}_{i+1}" for i in range(len(indices))])
            groups.append((f"Cyton_{suffix}", kind, list(indices), [(label, unit) for label in labels]))
    return groups


class Session:
    """Serialize all XDF writes; preview buffers never drive acquisition."""

    def __init__(self, args):
        self.args = args
        name = datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
        self.path = args.out_dir / (name + "_" + safe_name(args.label))
        self.path.mkdir(parents=True, exist_ok=False)
        self.raw_path = self.path / "raw"
        self.raw_path.mkdir()
        self.stop = threading.Event()
        self.lock = threading.RLock()
        self.preview_lock = threading.RLock()
        self._close_lock = threading.Lock()
        self._closed = False
        self._recording_finalized = False
        self._exports_started = False
        self.writer = XdfWriter(self.raw_path / "streams.xdf")
        self.workers = []
        self.outlets = []
        self.frames = {}
        self.series = {}
        self.series_labels = {}
        self.status = {}
        self.errors = []
        self.events = deque(maxlen=8)
        self.neon_events = queue.Queue()
        self.gopro_targets = set()
        self.gopro_ready = set()
        self.gopro_clips = []
        self.gopro_auto_pending = not args.manual_gopro_recording
        self.unix_to_lsl = local_clock() - time.time()
        self.manifest = {
            "started": datetime.now().astimezone().isoformat(),
            "simulated": args.simulate,
            "storage": {"raw": "raw", "diagnostics": "sync_diagnostics", "video_paths_relative_to": "raw"},
            "settings": {k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()},
            "streams": [], "videos": [], "errors": self.errors,
            "gopro_recordings": self.gopro_clips, "aligned_videos": [], "sync_flashes": [],
            "timing": {
                "GoPro": "PC frame arrival on LSL clock, not sensor exposure time",
                "Neon": "PC receipt on LSL clock; original phone Unix seconds and periodic time-echo offsets retained",
                "Cyton_direct": "BrainFlow PC Unix timestamps mapped to LSL with periodic wall-to-LSL offset tracking",
                "external_LSL": "original timestamps plus periodic LSL clock offsets (XDF sender-clock collection times)",
                "xdf_clock_offset_domain": "sender",
                "video": "constant-rate MP4; use frame CSV or XDF for actual timing",
            },
        }
        try:
            self.markers = self.outlet("Session_Events", "Markers", [("event", "")], 0, "string")
            self.save_manifest()
        except BaseException:
            self.stop.set()
            self.writer.close()
            raise

    def save_manifest(self):
        with self.lock:
            temp = self.raw_path / "session.json.tmp"
            temp.write_text(json.dumps(self.manifest, indent=2), encoding="utf-8")
            temp.replace(self.raw_path / "session.json")

    def set_status(self, name, value):
        with self.preview_lock:
            changed = self.status.get(name) != value
            self.status[name] = value
        if changed:
            print(f"[{name}] {value}", flush=True)

    def fail(self, name, exc):
        with self.lock:
            self.errors.append({"source": name, "error": str(exc), "time": time.time()})
        self.set_status(name, f"ERROR: {exc}")
        try:
            self.save_manifest()
        except OSError as save_error:
            print(f"Could not save session error: {save_error}", flush=True)

    def spawn(self, name, fn, *args):
        def guarded():
            try:
                if not self.stop.is_set():
                    fn(*args)
            except Exception as exc:
                self.fail(name, exc)
                traceback.print_exc()
        worker = threading.Thread(name=name, target=guarded, daemon=False)
        self.workers.append(worker)
        worker.start()
        return worker

    def register(self, info, local=False):
        with self.lock:
            sid = self.writer.add_stream(info.as_xml(), info.channel_format(), info.channel_count())
            if local:
                self.writer.write_clock_offset(sid, local_clock(), 0.0)
            self.manifest["streams"].append({"id": sid, "name": info.name(),
                                             "source_id": info.source_id()})
            return sid

    def outlet(self, name, kind, channels, rate=0, fmt="double64"):
        info = StreamInfo(name, kind, len(channels), rate, fmt,
                          f"molin-{self.path.name}-{name}")
        info.desc().append_child_value("session", self.path.name)
        policy = ("Neon" if name.startswith("Neon") else "GoPro" if name.startswith("GoPro")
                  else "Cyton_direct" if name.startswith("Cyton") else None)
        info.desc().append_child_value("timestamp_policy", self.manifest["timing"].get(policy, "LSL clock"))
        desc = info.desc().append_child("channels")
        for label, unit in channels:
            ch = desc.append_child("channel")
            ch.append_child_value("label", label)
            ch.append_child_value("unit", unit)
        outlet = StreamOutlet(info)
        self.outlets.append(outlet)
        return outlet, self.register(info, local=True)

    def push(self, stream, samples, stamps):
        outlet, sid = stream
        with self.lock:
            self.writer.write_samples(sid, stamps, samples)
        for sample, stamp in zip(samples, stamps):
            outlet.push_sample(list(sample), float(stamp))

    def marker(self, label, stamp=None):
        stamp = local_clock() if stamp is None else stamp
        self.push(self.markers, [[label]], [stamp])
        with self.lock:
            self.events.append(label)
        self.neon_events.put(label)

    def start_gopros(self):
        with self.lock:
            if self.stop.is_set() or not self.gopro_targets:
                return
            if self.gopro_clips and self.gopro_clips[-1]["stop_lsl"] is None:
                return
            self.gopro_auto_pending = False
            title = "gopro_" + datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
            stamp = local_clock()
            self.gopro_clips.append({"title": title, "start_lsl": stamp, "stop_lsl": None,
                                     "cameras": sorted(self.gopro_targets)})
            self.marker("GOPRO_RECORDING_START " + title, stamp)
        self.set_status("GoPro group", "Recording " + title)
        self.save_manifest()

    def stop_gopros(self):
        with self.lock:
            self.gopro_auto_pending = False
            if not self.gopro_clips or self.gopro_clips[-1]["stop_lsl"] is not None:
                return
            clip = self.gopro_clips[-1]
            clip["stop_lsl"] = local_clock()
            self.marker("GOPRO_RECORDING_STOP " + clip["title"], clip["stop_lsl"])
        self.set_status("GoPro group", "Preview only; stopped " + clip["title"])
        self.save_manifest()

    def camera_ready(self, name):
        with self.lock:
            self.gopro_ready.add(name)
            if self.gopro_auto_pending and self.gopro_targets and self.gopro_targets <= self.gopro_ready:
                self.start_gopros()

    def request_stop(self):
        # Wake producers before writing stop markers or flushing the manifest.
        self.stop.set()
        self.stop_gopros()

    def preview_frame(self, name, frame, stamp, source_unix=float("nan")):
        import cv2
        h, w = frame.shape[:2]
        small = cv2.resize(frame, (min(w, 640), max(1, round(h * min(w, 640) / w))))
        with self.preview_lock:
            self.frames[name] = (stamp, small, source_unix, (w, h))

    def sync_flash_marker(self, burst, phase, extra=None):
        stamp = local_clock()
        with self.lock:
            clip = self.gopro_clips[-1] if self.gopro_clips else None
            title = clip["title"] if clip and clip["stop_lsl"] is None else "preview"
            entry = {"burst": burst, "phase": phase, "lsl_timestamp": stamp, "recording_title": title}
            if extra:
                entry.update(extra)
            self.manifest["sync_flashes"].append(entry)
            self.marker(f"SYNC_FLASH {burst} {phase} {title}", stamp)
        self.save_manifest()

    def blink_nodes(self, reason="manual"):
        """Trigger an immediate GPIO LED sync burst on all active Raspberry Pi nodes."""
        with self.lock:
            nodes = [dict(n) for n in self.manifest.get("gopro_nodes", []) if n.get("recording_id")]
        if not nodes:
            self.set_status("LED sync", "No active camera nodes to blink")
            return
        self.marker(f"LED_SYNC_TRIGGER {reason}")
        self.set_status("LED sync", f"Triggering LED burst on {len(nodes)} node(s)...")

        def run():
            from concurrent.futures import ThreadPoolExecutor

            def one(entry):
                client = NodeClient(entry["address"], entry["port"], timeout=8.0)
                return entry["node"], client.blink(reason=reason)

            ok = 0
            with ThreadPoolExecutor(max_workers=len(nodes)) as pool:
                for fut in [pool.submit(one, n) for n in nodes]:
                    try:
                        node_name, info = fut.result()
                        ok += 1
                        if info:
                            self.set_status(f"LED {node_name}", f"Burst {info.get('burst', 'ok')}")
                    except Exception as exc:
                        self.set_status("LED sync", f"Node blink failed: {exc}")
            self.set_status("LED sync", f"Completed LED burst on {ok}/{len(nodes)} node(s)")

        threading.Thread(target=run, name="BlinkNodes", daemon=True).start()

    def preview_data(self, name, samples, stamps, label=None):
        records = [(float(t), list(v)) for t, v in zip(stamps, samples)]
        with self.preview_lock:
            buf = self.series.setdefault(name, deque(maxlen=20000))
            buf.extend(records)
            cutoff = local_clock() - max(self.args.window, 2)
            while buf and buf[0][0] < cutoff:
                buf.popleft()
            self.series_labels[name] = label or name

    def snapshot(self, series_names=None):
        """Copy display histories without holding the recording/write lock."""
        with self.preview_lock:
            names = self.series if series_names is None else series_names
            return (dict(self.frames), {k: list(self.series[k]) for k in names if k in self.series},
                    dict(self.status), dict(self.series_labels))

    def close(self):
        """Finalize once, even when two callers request shutdown together."""
        with self._close_lock:
            if not self._closed:
                self._finalize()

    def _finalize(self):
        if not self._recording_finalized:
            self._finish_recording()
        with session_lock(self.path):
            self._save_and_export()

    def _save_and_export(self):
        # A failed manifest write can be retried without writing another stop
        # marker, closing a producer twice, or repeating completed exports.
        # Keep successful manual composites made between two save attempts.
        saved = json.loads((self.raw_path / "session.json").read_text(encoding="utf-8"))
        combined = {v["file"]: v for v in saved.get("combined_videos", [])}
        combined.update({v["file"]: v for v in self.manifest.get("combined_videos", [])})
        if combined:
            self.manifest["combined_videos"] = list(combined.values())
        self.save_manifest()
        if not self._exports_started:
            self._exports_started = True
            if self.manifest["xdf_finalized"]:
                self._export_recording()
        self.save_manifest()
        self._closed = True
        print(f"Saved session: {self.path}", flush=True)

    def _finish_recording(self):
        try:
            self.request_stop()
        except Exception as exc:
            self.fail("Stop recording", exc)
        # Producers own their resources and must finish before XDF is finalized.
        notice_at = time.monotonic() + 5
        for worker in self.workers:
            while worker.is_alive():
                worker.join(1)
                if worker.is_alive() and time.monotonic() >= notice_at:
                    print(f"Waiting for {worker.name} to release recording resources...", flush=True)
                    notice_at = time.monotonic() + 5
        try:
            self.marker("SESSION_STOP")
        except Exception as exc:
            self.fail("Session stop marker", exc)
        with self.lock:
            self.manifest["sample_counts"] = self.writer.sample_counts
            self.manifest["xdf_finalized"] = False
            try:
                self.writer.close()
                self.manifest["xdf_finalized"] = True
            except Exception as exc:
                # XdfWriter always closes its file, even if a footer/flush fails.
                # Keep that failure visible and do not export an incomplete XDF.
                self.fail("XDF finalization", exc)
            self.manifest["finished"] = datetime.now().astimezone().isoformat()
            with self.preview_lock:
                self.manifest["status"] = dict(self.status)
            self._recording_finalized = True

    def _export_recording(self):
        """Best-effort derived files, after source files and manifest are saved."""
        if self.manifest.get("gopro_transport") == "raspberry_pi_nodes":
            # Camera videos are still on the nodes; exports run after ingest_nodes.py.
            self.manifest["exports_deferred"] = "Run ingest_nodes.py to collect node videos and export"
            print("Camera videos are on the Raspberry Pi nodes. Collect them and export with:\n"
                  f'  python scripts/ingest_nodes.py "{self.path}"', flush=True)
            return
        calibrated = False
        if self.manifest.get("sync_flashes") and any(v.get("frames", 0) for v in self.manifest["videos"]):
            try:
                from calibrate_sync import calibrate_session
                print("SYNC FLASH detected: automatically calibrating video feeds...", flush=True)
                calibrate_session(self.path, automatic=True)
                calibrated = True
                self.manifest["video_sync"] = {"status": "calibrated", "calibration": calibration_path(self.path).relative_to(self.path).as_posix()}
            except Exception as exc:
                self.manifest["video_sync"] = {"status": "calibration_failed", "reason": str(exc)}
                self.fail("Automatic video calibration", exc)
                print(f'For manual screen selection: python scripts/calibrate_sync.py "{self.path}"', flush=True)
            if calibrated:
                try:
                    from sync_xdf import export_synced_xdf
                    output = export_synced_xdf(self.path)
                    self.manifest["video_sync"]["xdf"] = output.name
                except Exception as exc:
                    self.fail("Video XDF export", exc)
        if self.args.sync_gopro_videos:
            clips = {clip["title"]: clip for clip in self.gopro_clips}
            for video in self.manifest["videos"]:
                if video.get("recording_title") in clips and video.get("frames", 0):
                    clip = clips[video["recording_title"]]
                    try:
                        print(f"Aligning {video['file']} to the common GoPro timeline...", flush=True)
                        result = align_gopro_video(self.raw_path / video["file"], self.raw_path / video["frame_times"],
                                                   clip["start_lsl"], clip["stop_lsl"], self.args.gopro_fps)
                        self.manifest["aligned_videos"].append(result)
                    except Exception as exc:
                        self.fail("GoPro alignment", exc)
        if not self.args.no_combined_video and any(v.get("frames", 0) for v in self.manifest["videos"]):
            try:
                from combine_videos import combine_session
                result = combine_session(self.path, require_calibration=calibrated)
                if result is not None:
                    self.manifest.setdefault("combined_videos", []).append(result)
            except Exception as exc:
                self.fail("Combined video", exc)


class VideoSink:
    """One encoded frame has exactly one CSV row and one XDF clock sample."""

    def __init__(self, session, name, fps, metadata=None, preview_name=None, preview=True):
        self.session, self.name, self.fps = session, name, fps
        self.preview_name = preview_name or name
        self.preview_enabled = preview
        self.path = session.raw_path / (safe_name(name) + ".mp4")
        self.csv_path = self.path.with_suffix(".frames.csv")
        self.writer = None
        self.file = None
        self.count = 0
        self.shape = None
        self.stream = session.outlet(name + "_Frames", "VideoFrameClock",
                                     [("frame_index", "count"), ("source_unix_seconds", "s")])
        with session.lock:
            session.manifest["videos"].append({"name": name, "file": self.path.name,
                "frame_times": self.csv_path.name, "fps": fps, **(metadata or {})})

    def write(self, frame, stamp, source_unix=float("nan")):
        import cv2
        if self.writer is None:
            h, w = frame.shape[:2]
            self.shape = frame.shape
            self.writer = cv2.VideoWriter(str(self.path), cv2.VideoWriter_fourcc(*"mp4v"),
                                          self.fps, (w, h))
            if not self.writer.isOpened():
                raise RuntimeError(f"Could not open MP4 writer: {self.path}")
            self.file = self.csv_path.open("w", newline="", encoding="utf-8")
            self.rows = csv.writer(self.file)
            self.rows.writerow(["frame_index", "lsl_timestamp", "source_unix_seconds"])
        if frame.shape != self.shape:
            raise RuntimeError("Video resolution changed during recording")
        self.writer.write(frame)
        self.rows.writerow([self.count, f"{stamp:.9f}", source_unix if math.isfinite(source_unix) else ""])
        self.session.push(self.stream, [[self.count, source_unix]], [stamp])
        self.count += 1
        if self.count % 30 == 0:
            self.file.flush()
        # Only preview is downsampled; the saved frame above keeps its resolution.
        if self.preview_enabled:
            self.session.preview_frame(self.preview_name, frame, stamp, source_unix)

    def close(self):
        try:
            if self.writer is not None:
                self.writer.release()
        finally:
            try:
                if self.file is not None:
                    self.file.close()
            finally:
                with self.session.lock:
                    for video in self.session.manifest["videos"]:
                        if video["name"] == self.name:
                            video["frames"] = self.count


class GoProRecorder:
    """Each worker owns its encoder; all use the same immutable clip boundaries."""

    def __init__(self, session, name, metadata=None):
        self.session, self.name, self.metadata = session, name, metadata or {}
        self.sink = None
        self.title = None
        self.clock = session.outlet(name + "_StreamFrames", "VideoFrameClock", [("frame_index", "count")])
        self.count = 0

    def close(self):
        if self.sink is not None:
            self.sink.close()
            self.sink = None
        self.title = None

    def idle(self):
        with self.session.lock:
            active = next((c for c in self.session.gopro_clips if c["title"] == self.title), None)
            ended = active is not None and active["stop_lsl"] is not None
        if ended:
            self.close()

    def write(self, frame, stamp):
        self.session.preview_frame(self.name, frame, stamp)
        self.session.push(self.clock, [[self.count]], [stamp])
        self.count += 1
        self.session.camera_ready(self.name)
        with self.session.lock:
            clip = next((dict(c) for c in reversed(self.session.gopro_clips)
                         if c["start_lsl"] <= stamp and (c["stop_lsl"] is None or stamp < c["stop_lsl"])), None)
        if clip is None:
            self.idle()
            return
        if self.title != clip["title"]:
            self.close()
            self.title = clip["title"]
            self.sink = VideoSink(self.session, self.name + "_" + self.title, self.session.args.gopro_fps,
                                 {**self.metadata, "recording_title": self.title, "camera_slot": self.name},
                                 preview=False)
        self.sink.write(frame, stamp)


def align_gopro_video(path, frame_times, start, stop, fps):
    """Make an equal-duration playback copy; disclose every held/blank frame."""
    with session_lock(Path(path).parent):
        return _align_gopro_video(path, frame_times, start, stop, fps)


def _align_gopro_video(path, frame_times, start, stop, fps):
    import cv2
    from video_sync import corrected_timestamps, read_frame_times
    if (stop is None or not all(math.isfinite(v) for v in (start, stop, fps))
            or stop <= start or fps <= 0):
        raise ValueError("Alignment requires finite clip boundaries and a positive finite frame rate")
    stamps, _ = read_frame_times(frame_times)
    stamps, calibration = corrected_timestamps(path.parent, path.name, stamps)
    output = path.with_name(path.stem + "_aligned.mp4")
    suffix = 1
    while output.exists() or output.with_suffix(".frames.csv").exists():
        suffix += 1
        output = path.with_name(f"{path.stem}_aligned_{suffix}.mp4")
    csv_path = output.with_suffix(".frames.csv")
    count = math.ceil((stop-start) * fps)
    held = blank = 0
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".aligned_") as folder:
        temporary_video = Path(folder) / output.name
        temporary_csv = Path(folder) / csv_path.name
        with ExitStack() as cleanup:
            capture = cv2.VideoCapture(str(path))
            cleanup.callback(capture.release)
            ok, upcoming = capture.read()
            if not ok:
                raise RuntimeError(f"Cannot decode {path.name}")
            height, width = upcoming.shape[:2]
            current = np.zeros_like(upcoming)
            writer = cv2.VideoWriter(str(temporary_video), cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height))
            cleanup.callback(writer.release)
            if not writer.isOpened():
                raise RuntimeError(f"Cannot write {output.name}")
            index, source_index, previous_index = 0, -1, -2
            with temporary_csv.open("w", newline="", encoding="utf-8") as file:
                rows = csv.writer(file)
                rows.writerow(["frame_index", "lsl_timestamp", "source_frame_index", "source_lsl_timestamp", "held_frame"])
                for i in range(count):
                    stamp = start + i/fps
                    while index < len(stamps) and stamps[index] <= stamp:
                        if upcoming is None:
                            raise RuntimeError("Source video has fewer frames than its timestamp CSV")
                        current = upcoming
                        source_index = index
                        index += 1
                        ok, upcoming = capture.read()
                        if not ok:
                            upcoming = None
                    repeated = source_index >= 0 and source_index == previous_index
                    held += int(repeated)
                    blank += int(source_index < 0)
                    writer.write(current)
                    rows.writerow([i, f"{stamp:.9f}", source_index,
                                   stamps[source_index] if source_index >= 0 else "", int(repeated)])
                    previous_index = source_index
        temporary_csv.rename(csv_path)
        try:
            temporary_video.rename(output)
        except BaseException:
            csv_path.unlink()
            raise
    return {"file": output.name, "frame_times": csv_path.name, "source": path.name,
            "frames": count, "fps": fps, "held_frames": held, "blank_frames": blank,
            "start_lsl": start, "stop_lsl": stop, "calibration": calibration}


def gopro_worker(session, camera, index):
    import cv2
    from gopro_lsl import STATUS_CHANNELS
    name = f"GoPro_{index + 1}"
    sink = GoProRecorder(session, name, {"camera": camera.label, "base_url": camera.base_url})
    capture = None
    status_stream = session.outlet(name + "_Status", "CameraStatus",
                                   [(label, unit) for _, label, unit in STATUS_CHANNELS], 2)

    def poll_status(status_camera):
        while not session.stop.is_set():
            stamp = local_clock()
            try:
                state = status_camera.raw_status()
                values = [float(state.get(str(sid), float("nan"))) for sid, _, _ in STATUS_CHANNELS]
            except Exception as exc:
                session.set_status(name + " status", str(exc))
            else:
                # Storage failures must reach the worker guard, not masquerade
                # as a recoverable camera/network failure.
                session.push(status_stream, [values], [stamp])
            session.stop.wait(.5)

    def stop_camera():
        try:
            camera.webcam_stop()
        except Exception as exc:
            session.fail(name + " stop", exc)

    try:
        session.set_status(name, f"Starting {camera.label}")
        result = camera.webcam_start_auto(port=session.args.base_port + index,
                                           resolution=session.args.resolution)
        # Bind the decoder immediately; a delay discards early H.264 headers.
        if session.stop.is_set():
            return
        session.set_status(name, "Waiting for video headers / first decodable frame")
        bind_ip = camera.host_ip or "0.0.0.0"
        url = (f"udp://@{bind_ip}:{result['port']}?overrun_nonfatal=1"
               "&fifo_size=1000000&timeout=3000000")
        capture = cv2.VideoCapture(url, cv2.CAP_FFMPEG, [
            cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 10000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 3000])
        if not capture.isOpened():
            raise RuntimeError(f"No decodable video at {bind_ip}:{result['port']}; check USB and inbound UDP firewall rules")
        # A second HTTP client avoids sharing a requests.Session across workers.
        from gopro_control import GoProHttp
        status_camera = GoProHttp(camera.base_url, timeout=2)
        session.spawn(name + " status", poll_status, status_camera)
        last = time.monotonic()
        while not session.stop.is_set():
            sink.idle()
            if not capture.grab():
                session.set_status(name, "Waiting for decodable video (headers/keyframe or packet loss)")
                if time.monotonic() - last > session.args.stall_timeout:
                    raise RuntimeError("Video stalled; saved frames retained")
                session.stop.wait(.01)
                continue
            stamp = local_clock()
            ok, frame = capture.retrieve()
            if ok:
                sink.write(frame, stamp)
                last = time.monotonic()
                session.set_status(name, "Recording" if sink.sink is not None else "Live preview")
            else:
                session.set_status(name, "Waiting for a decoded frame")
                if time.monotonic() - last > session.args.stall_timeout:
                    raise RuntimeError("Video stalled; saved frames retained")
                session.stop.wait(.01)
    finally:
        with ExitStack() as cleanup:
            cleanup.callback(stop_camera)
            cleanup.callback(sink.close)
            if capture is not None:
                cleanup.callback(capture.release)


def neon_offset_sample(estimate, pc_unix_minus_lsl):
    """Phone-to-LSL clock offset from the quickest quarter of time-echo round trips."""
    trips = np.asarray(estimate.roundtrip_duration_ms.measurements, dtype=float)
    offsets = np.asarray(estimate.time_offset_ms.measurements, dtype=float)  # PC Unix - phone, ms
    pc_minus_phone = float(np.median(offsets[trips <= np.percentile(trips, 25)])) / 1000
    return [pc_minus_phone - pc_unix_minus_lsl, pc_minus_phone, pc_unix_minus_lsl,
            float(trips.min()) / 1000, float(np.median(trips)) / 1000, float(len(trips))]


def gopro_node_worker(session, node, index):
    """Start a Pi node's recording, show its forwarded preview, and log its clock offset.

    The node saves the camera stream itself. A preview or Wi-Fi failure here is
    reported but never ends the session: the node keeps recording until Stop.
    """
    import cv2
    args = session.args
    name = f"GoPro_{index + 1}"
    preview_port = args.node_preview_port + index
    client = NodeClient(node["address"], node["port"])
    entry = {"slot": name, "node": node["name"], "address": node["address"], "port": node["port"],
             "preview_port": preview_port}
    if node.get("led_roi") is not None:
        entry["led_roi"] = list(node["led_roi"])
    if node.get("neon_reference"):
        entry["neon_reference"] = True
    with session.lock:
        session.manifest["gopro_nodes"].append(entry)
    clock = session.outlet(name + "_NodeClock", "ClockOffset",
                           [("laptop_minus_node", "s"), ("round_trip", "s")])
    started = False

    def ping_loop():
        pinger = NodeClient(node["address"], node["port"], timeout=2)
        final = False
        while True:
            try:
                offset, trip, stamp = measure_offset(pinger, local_clock)
                session.push(clock, [[offset, trip]], [stamp])
            except Exception as exc:
                session.set_status(name + " clock", f"Clock ping failed: {exc}")
            if final:
                return
            # After Stop, take one last measurement to bracket the end of the recording.
            final = session.stop.wait(10)

    def status_loop():
        poller = NodeClient(node["address"], node["port"], timeout=2)
        while not session.stop.wait(2):
            try:
                state = poller.status().get("recording") or {}
            except Exception as exc:
                session.set_status(name + " node", f"Unreachable ({exc.__class__.__name__}); node keeps recording")
                continue
            led_bursts = state.get("led_bursts", 0)
            led_note = f", {led_bursts} LED burst(s)" if led_bursts else ""
            session.set_status(name + " node", f"{state.get('fps', 0):.0f} fps saved on node, "
                               f"{state.get('bytes', 0)/1e9:.2f} GB{led_note}, last data {state.get('last_data_age_s', '?')} s ago")

    try:
        session.set_status(name, f"Starting node {node['name']} ({node['address']})")
        while not session.stop.is_set():
            try:
                reply = client.start(session.path.name, name, preview_port)
                break
            except NodeConflict as exc:
                # An earlier session's Stop never reached this node. That session is
                # over, so finish its recording (kept on the node) and start this one.
                try:
                    previous = client.stop()
                except Exception as stop_exc:
                    session.set_status(name, f"Node busy ({exc}); stop retry failed ({stop_exc.__class__.__name__})")
                    session.stop.wait(3)
                    continue
                with session.lock:
                    entry["stopped_previous_recording"] = previous
                session.set_status(name, f"Stopped a recording left from an earlier session ({exc})")
            except Exception as exc:
                session.set_status(name, f"Waiting for node {node['name']}: {exc.__class__.__name__}")
                session.stop.wait(3)
        else:
            return
        started = True
        recording = reply.get("recording", {})
        with session.lock:
            entry.update({"recording_id": recording.get("recording_id"), "camera": reply.get("camera"),
                          "lsl_stream": f"GoProNode_{node['name']}_Frames", "node_lsl": reply.get("lsl"),
                          "led": reply.get("led")})
            if "led_roi" not in entry and reply.get("led_roi") is not None:
                entry["led_roi"] = reply["led_roi"]
        session.save_manifest()
        session.spawn(name + " clock", ping_loop)
        session.spawn(name + " node status", status_loop)
        url = (f"udp://@0.0.0.0:{preview_port}?overrun_nonfatal=1&fifo_size=1000000&timeout=3000000")
        while not session.stop.is_set():
            capture = cv2.VideoCapture(url, cv2.CAP_FFMPEG, [
                cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 10000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 3000])
            try:
                last = time.monotonic()
                while capture.isOpened() and not session.stop.is_set():
                    if not capture.grab():
                        if time.monotonic() - last > args.stall_timeout:
                            break
                        session.stop.wait(.01)
                        continue
                    stamp = local_clock()
                    ok, frame = capture.retrieve()
                    if ok:
                        session.preview_frame(name, frame, stamp)
                        session.camera_ready(name)
                        last = time.monotonic()
                        session.set_status(name, "Preview (recording on node)")
            finally:
                capture.release()
            if not session.stop.is_set():
                session.set_status(name, "Preview stalled; node keeps recording. Reconnecting...")
                session.stop.wait(2)
    finally:
        if started:
            for attempt in range(3):
                try:
                    summary = client.stop()
                    with session.lock:
                        entry["stopped"] = summary
                    break
                except Exception as exc:
                    if attempt == 2:
                        session.fail(name + " node stop", f"{exc}; the node may still be recording")
                    else:
                        time.sleep(2)
            session.save_manifest()


def neon_worker(session):
    args = session.args
    session.set_status("Neon connection", f"Connecting to {args.neon_address}:{args.neon_port}"
                       if args.neon_address else "Discovering on the local network")
    device = connect_neon(args.neon_address, args.neon_port, args.discovery_timeout)
    if session.stop.is_set():
        device.close()
        return
    sink = overlay_sink = None
    children = []
    local_stop = threading.Event()
    recording_id = None

    def gaze_loop():
        last = time.monotonic()
        while not session.stop.is_set() and not local_stop.is_set():
            gaze = device.receive_gaze_datum(timeout_seconds=.2)
            if gaze is None:
                if time.monotonic() - last > args.stall_timeout:
                    session.set_status("Neon gaze", "No recent gaze")
                continue
            stamp = local_clock()
            values = [float(gaze.x), float(gaze.y), float(gaze.worn), float(gaze.timestamp_unix_seconds)]
            session.push(gaze_stream, [values], [stamp])
            session.preview_data("Neon_Gaze", [values], [stamp])
            last = time.monotonic()
            session.set_status("Neon gaze", "Recording")

    def offset_loop():
        # Phone-to-PC clock checks let calibrate_sync.py and neon_sync.py track
        # phone clock drift across multi-hour recordings.
        final = False
        while not local_stop.is_set():
            try:
                estimate = device.estimate_time_offset(number_of_measurements=40)
            except Exception as exc:
                session.set_status("Neon clock", f"Offset check failed: {exc}")
            else:
                if estimate is None:
                    if getattr(device, "time_echo_port", True) is None:
                        session.set_status("Neon clock", "Companion app does not support offset checks")
                        return
                    session.set_status("Neon clock", "Offset check unavailable; will retry")
                else:
                    try:
                        values = neon_offset_sample(estimate, time.time() - local_clock())
                    except Exception as exc:
                        session.set_status("Neon clock", f"Offset parse failed: {exc}")
                    else:
                        session.push(offset_stream, [values], [local_clock()])
                        session.set_status("Neon clock", f"Offset checked (round trip {values[3]*1000:.0f} ms)")
            if final or local_stop.is_set():
                return
            # After Stop, take one last measurement to bracket the end of the recording.
            final = session.stop.wait(args.neon_offset_interval)

    def event_loop():
        while not (session.stop.is_set() or local_stop.is_set()) or not session.neon_events.empty():
            try:
                label = session.neon_events.get(timeout=.2)
            except queue.Empty:
                continue
            try:
                device.send_event(label)
            except Exception as exc:
                session.set_status("Neon events", str(exc))

    try:
        sink = VideoSink(session, "Neon_Scene", args.neon_fps)
        if args.record_gaze_overlay:
            overlay_sink = VideoSink(session, "Neon_Scene_Gaze", args.neon_fps,
                {"gaze_overlay": "nearest received gaze within 100 ms on phone clock"}, preview=False)
        gaze_stream = session.outlet("Neon_Gaze", "Gaze", [
            ("gaze_x", "pixels"), ("gaze_y", "pixels"), ("worn", "bool"),
            ("source_unix_seconds", "s")])
        offset_stream = session.outlet("Neon_ClockOffset", "ClockOffset", [
            ("lsl_minus_phone", "s"), ("pc_unix_minus_phone", "s"), ("pc_unix_minus_lsl", "s"),
            ("round_trip_min", "s"), ("round_trip_median", "s"), ("measurements", "count")])
        if not args.no_neon_recording:
            recording_id = device.recording_start()
            with session.lock:
                session.manifest["neon_recording_id"] = recording_id
            session.save_manifest()
        children.append(session.spawn("Neon gaze", gaze_loop))
        children.append(session.spawn("Neon events", event_loop))
        children.append(session.spawn("Neon clock", offset_loop))
        last = time.monotonic()
        while not session.stop.is_set():
            frame = device.receive_scene_video_frame(timeout_seconds=.2)
            if frame is None:
                if time.monotonic() - last > args.stall_timeout:
                    session.set_status("Neon scene", "No recent scene frames")
                continue
            stamp = local_clock()
            sink.write(frame.bgr_pixels, stamp, frame.timestamp_unix_seconds)
            if overlay_sink is not None:
                with session.preview_lock:
                    gaze_samples = list(session.series.get("Neon_Gaze", []))
                h, w = frame.bgr_pixels.shape[:2]
                overlay_sink.write(gaze_on_scene(frame.bgr_pixels, frame.timestamp_unix_seconds,
                                                (w, h), gaze_samples), stamp, frame.timestamp_unix_seconds)
            last = time.monotonic()
            session.set_status("Neon scene", "Recording")
    finally:
        local_stop.set()
        # Join producers first; attempt every cleanup even if an encoder/CSV
        # fails to close. The owned Companion recording must still be saved.
        with ExitStack() as cleanup:
            cleanup.callback(device.close)
            if recording_id is not None:
                cleanup.callback(device.recording_stop_and_save)
            if overlay_sink is not None:
                cleanup.callback(overlay_sink.close)
            if sink is not None:
                cleanup.callback(sink.close)
            for child in children:
                cleanup.callback(child.join)


def cyton_worker(session):
    from brainflow.board_shim import BoardShim, BrainFlowInputParams
    args = session.args
    params = BrainFlowInputParams()
    params.serial_port = args.cyton_port
    params.timeout = 10
    board = BoardShim(args.board_id, params)
    prepared = started = False
    rate = BoardShim.get_sampling_rate(args.board_id)
    timestamp = BoardShim.get_timestamp_channel(args.board_id)
    description = BoardShim.get_board_descr(args.board_id)
    groups = [(name, indices, session.outlet(name, kind, channels, rate))
              for name, kind, indices, channels in cyton_channel_groups(description)]
    rows = BoardShim.get_num_rows(args.board_id)
    raw = session.outlet("Cyton_Raw", "BrainFlowRaw", [(f"row_{i}", "") for i in range(rows)], rate)
    with session.lock:
        session.manifest["brainflow_board_description"] = description

    def measure_unix_to_lsl():
        samples = [local_clock() - time.time() for _ in range(5)]
        return float(np.median(samples))

    unix_to_lsl = session.unix_to_lsl
    next_clock_refresh = time.monotonic() + 10.0
    clock_history = [{"lsl": local_clock(), "lsl_minus_unix": unix_to_lsl}]

    def drain():
        nonlocal unix_to_lsl, next_clock_refresh
        now_mono = time.monotonic()
        if now_mono >= next_clock_refresh:
            unix_to_lsl = measure_unix_to_lsl()
            clock_history.append({"lsl": local_clock(), "lsl_minus_unix": unix_to_lsl})
            next_clock_refresh = now_mono + 10.0
        data = board.get_board_data()
        if data.shape[1]:
            stamps = data[timestamp] + unix_to_lsl
            session.push(raw, data.T.tolist(), stamps)
            session.preview_data("Cyton_Raw", data.T.tolist(), stamps)
            for name, indices, stream in groups:
                values = data[indices].T.tolist()
                session.push(stream, values, stamps)
                session.preview_data(name, values, stamps)
            session.set_status("Cyton", "Recording")

    try:
        session.set_status("Cyton", f"Connecting on {args.cyton_port}")
        board.prepare_session()
        prepared = True
        board.start_stream()
        started = True
        while not session.stop.wait(.02):
            drain()
    finally:
        try:
            if started:
                board.stop_stream()
                drain()
        finally:
            if len(clock_history) > 1:
                offsets = [c["lsl_minus_unix"] for c in clock_history]
                with session.lock:
                    session.manifest["cyton_clock_checks"] = {
                        "count": len(clock_history),
                        "max_wall_clock_shift_ms": round((max(offsets) - min(offsets)) * 1000, 3),
                    }
            if prepared:
                board.release_session()


def external_lsl_worker(session):
    """Discover late streams; each inlet drains separately from discovery/UI."""
    consumers = {}

    def consume(info):
        inlet = StreamInlet(info, max_buflen=60, recover=True)
        try:
            full = inlet.info(timeout=5)
            inlet.open_stream(timeout=5)
            sid = session.register(full)
            due = 0
            got_offset = False
            correction = 0
            last = time.monotonic()
            pending = None
            while True:
                if session.stop.is_set() and pending is None:
                    # Take one last offset measurement to bracket shutdown, then
                    # drain the backlog present at shutdown without chasing a live sender.
                    try:
                        correction = inlet.time_correction(timeout=.1)
                    except LslTimeoutError:
                        pass
                    else:
                        now = local_clock()
                        with session.lock:
                            session.writer.write_clock_offset(sid, now - correction, correction)
                    pending = inlet.samples_available()
                if pending is not None and pending <= 0:
                    break
                if pending is None and local_clock() >= due:
                    try:
                        correction = inlet.time_correction(timeout=.25 if not got_offset else .05)
                    except LslTimeoutError:
                        due = local_clock() + 1
                    else:
                        got_offset = True
                        now = local_clock()
                        # Standard XDF / LabRecorder convention: collection_time on sender clock.
                        with session.lock:
                            session.writer.write_clock_offset(sid, now - correction, correction)
                        due = now + 5
                samples, stamps = inlet.pull_chunk(timeout=.05 if pending is None else 0,
                    max_samples=4096 if pending is None else min(4096, pending))
                if samples:
                    with session.lock:
                        session.writer.write_samples(sid, stamps, samples)
                    last = time.monotonic()
                    if full.channel_format() != 3:
                        times = np.asarray(stamps) + correction
                        # Foreign-epoch timestamps are shifted only for preview.
                        if abs(times[-1] - local_clock()) > 5:
                            times += local_clock() - times[-1]
                        # Keep each outlet separate, including same-name outlets.
                        session.preview_data("LSL:" + info.uid(), samples, times,
                                             label=f"{full.name()} ({full.type()})")
                    session.set_status(full.name(), "Recording LSL")
                elif time.monotonic() - last > session.args.stall_timeout:
                    idle_events = full.channel_format() == 3 or full.type().lower() in ("markers", "events")
                    session.set_status(full.name(), "Listening (no recent events)" if idle_events else "No recent LSL samples")
                if pending is not None:
                    if not samples:
                        break
                    pending -= len(samples)
        finally:
            inlet.close_stream()

    while not session.stop.is_set():
        consumers = {key: worker for key, worker in consumers.items() if worker.is_alive()}
        for info in resolve_streams(wait_time=1):
            if session.stop.is_set():
                break
            if info.source_id().startswith(f"molin-{session.path.name}-"):
                continue
            node_stream = info.source_id().startswith("gopro-node-")
            if node_stream and session.path.name not in info.source_id():
                continue  # another session's node recording
            if not node_stream and session.args.no_external_lsl:
                continue
            if (session.args.lsl_name and not node_stream
                    and not any(n.lower() in info.name().lower() for n in session.args.lsl_name)):
                continue
            key = info.uid()
            if key not in consumers:
                consumers[key] = session.spawn("LSL " + info.name(), consume, info)
        session.stop.wait(2)


def simulation_worker(session):
    import cv2
    names = [f"GoPro_{i+1}" for i in range(session.args.gopro_count)] + ["Neon_Scene"]
    sinks = [GoProRecorder(session, name) if name.startswith("GoPro_") else VideoSink(session, name, 15)
             for name in names]
    overlay_sink = VideoSink(session, "Neon_Scene_Gaze", 15, preview=False) if session.args.record_gaze_overlay else None
    eeg = session.outlet("Cyton_EEG", "EEG", [(f"EEG{i+1}", "uV") for i in range(8)], 250)
    accel = session.outlet("Cyton_Accel", "Accelerometer", [(axis, "g") for axis in ("X", "Y", "Z")], 250)
    gaze = session.outlet("Neon_Gaze", "Gaze", [("gaze_x", "pixels"), ("gaze_y", "pixels"),
                                                ("worn", "bool"), ("source_unix_seconds", "s")])
    start = local_clock()
    next_video = start
    sample_index = 0
    try:
        while not session.stop.wait(.01):
            now = local_clock()
            end = int((now - start) * 250)
            stamps = start + np.arange(sample_index, end) / 250
            if len(stamps):
                values = np.column_stack([25 * np.sin(2 * np.pi * (8+i) * (stamps-start)) for i in range(8)])
                session.push(eeg, values.tolist(), stamps)
                session.preview_data("Cyton_EEG", values.tolist(), stamps)
                movement = np.column_stack([.1*np.sin(stamps-start), .1*np.cos(stamps-start), np.ones(len(stamps))])
                session.push(accel, movement.tolist(), stamps)
                session.preview_data("Cyton_Accel", movement.tolist(), stamps)
                sample_index = end
            if now < next_video:
                continue
            t = now - start
            x, y = 320 + 200 * math.sin(t), 180 + 100 * math.cos(t)
            values = [[x, y, 1, time.time()]]
            session.push(gaze, values, [now])
            session.preview_data("Neon_Gaze", values, [now])
            for i, sink in enumerate(sinks):
                frame = np.zeros((360, 640, 3), dtype=np.uint8)
                frame[:] = ((30 + i*35) % 255, 35, 60)
                cv2.putText(frame, f"SIMULATED {sink.name}", (20, 45), cv2.FONT_HERSHEY_SIMPLEX, .8, (255,255,255), 2)
                cv2.putText(frame, f"{t:.1f} s", (20, 85), cv2.FONT_HERSHEY_SIMPLEX, .7, (255,255,255), 2)
                cv2.circle(frame, (int(x), int(y)), 18, (0,220,255), -1)
                source_stamp = values[0][3] if sink.name == "Neon_Scene" else float("nan")
                if isinstance(sink, GoProRecorder):
                    sink.write(frame, now)
                else:
                    sink.write(frame, now, source_stamp)
                if sink.name == "Neon_Scene" and overlay_sink is not None:
                    overlay_sink.write(gaze_on_scene(frame, source_stamp, (640, 360), [(now, values[0])]), now, source_stamp)
            next_video = now + 1/15
    finally:
        for sink in sinks:
            sink.close()
        if overlay_sink is not None:
            overlay_sink.close()


def _flush_vsync() -> bool:
    """Wait for the Windows DWM compositor VSync after a draw, if available."""
    if sys.platform != "win32":
        return False
    try:
        return ctypes.windll.dwmapi.DwmFlush() == 0
    except Exception:
        return False


class SyncFlash:
    """Nonblocking visible reference with non-periodic pulse widths and optional VSync flush."""

    # Distinct ON/OFF durations prevent periodic alias matches in auto-detection.
    DURATIONS = (0.18, 0.24, 0.30, 0.18, 0.24, 0.30)

    def __init__(self, session, pyplot=None):
        import matplotlib.pyplot as plt
        self.plt = pyplot or plt
        self.session = session
        self.figure = None
        self.phase = 0
        self.due = 0

    def start(self, _event=None):
        if self.figure is not None or self.session.stop.is_set():
            return
        self.burst = datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
        self.figure = self.plt.figure(figsize=(12, 8), facecolor="black")
        self.figure.canvas.manager.set_window_title("Sync flash - point every camera at this screen")
        self.figure.canvas.manager.full_screen_toggle()
        self.figure.canvas.mpl_connect("close_event", lambda _event: self.close("CANCELLED"))
        self.plt.show(block=False)
        figure = self.figure
        figure.canvas.draw()
        figure.canvas.flush_events()
        # GUI event dispatch can close the window or stop recording reentrantly.
        if not self._still_open(figure):
            return
        self.session.sync_flash_marker(self.burst, "BEGIN")
        self.phase = 0
        self.due = time.monotonic() + .4

    def tick(self):
        if self.figure is None or time.monotonic() < self.due:
            return
        if self.phase == 6:
            self.close("END")
            return
        white = self.phase % 2 == 0
        figure = self.figure
        figure.set_facecolor("white" if white else "black")
        figure.canvas.draw()
        figure.canvas.flush_events()
        if not self._still_open(figure):
            return
        draw_lsl = local_clock()
        flushed = _flush_vsync()
        extra = {"vsync_flushed": flushed, "draw_lsl": draw_lsl} if flushed else {"vsync_flushed": False}
        self.session.sync_flash_marker(self.burst, f"{'ON' if white else 'OFF'}_{self.phase//2+1}", extra=extra)
        self.due = time.monotonic() + self.DURATIONS[self.phase]
        self.phase += 1

    def _still_open(self, figure):
        if self.session.stop.is_set():
            self.close()
        return self.figure is figure

    def close(self, phase="CANCELLED"):
        if self.figure is not None:
            figure, self.figure = self.figure, None
            try:
                self.session.sync_flash_marker(self.burst, phase)
            finally:
                self.plt.close(figure)


def run_view(session, deadline):
    from live_view import LiveViewer
    viewer = LiveViewer(session, SyncFlash(session), gaze_on_scene)
    try:
        viewer.run(deadline)
    finally:
        viewer.close()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--view", action="store_true", help="show four cameras, Neon scene/gaze and EEG")
    parser.add_argument("--simulate", action="store_true", help="generate synthetic feeds without touching devices")
    parser.add_argument("--duration", type=float, default=0, help="stop after this many seconds; 0 means until stopped")
    parser.add_argument("--out-dir", type=Path, default=PACKAGE_ROOT / "recordings")
    parser.add_argument("--label", default="session")
    parser.add_argument("--gopro-count", type=int, default=4, help="expected camera count and number of preview slots")
    parser.add_argument("--no-gopro", action="store_true")
    parser.add_argument("--gopro-nodes", nargs="?", type=Path, const=DEFAULT_NODES_CONFIG,
                        help="use Raspberry Pi camera nodes listed in this JSON (default gopro_nodes.json) instead of USB GoPros")
    parser.add_argument("--base-port", type=int, default=8554)
    parser.add_argument("--resolution", type=int, help="GoPro webcam resolution code")
    parser.add_argument("--gopro-fps", type=float, default=30, help="MP4 playback rate; actual frame times are saved separately")
    parser.add_argument("--manual-gopro-recording", action="store_true", help="wait for START ALL; otherwise start together once all detected cameras deliver video")
    parser.add_argument("--sync-gopro-videos", action="store_true", help="on session exit, also export equal-duration GoPro playback copies on the common LSL timeline")
    parser.add_argument("--no-combined-video", action="store_true", help="skip the automatic combined.mp4 split-screen export on session exit")
    parser.add_argument("--neon-fps", type=float, default=30)
    parser.add_argument("--network-config", type=Path, default=DEFAULT_CONFIG,
                        help="saved Neon connection settings (default: packaged neon_connection.json)")
    parser.add_argument("--neon-address", help="Companion IPv4; overrides saved setting; auto forces discovery")
    parser.add_argument("--neon-port", type=int, help="Companion API port; overrides saved setting (default 8080)")
    parser.add_argument("--no-neon", action="store_true")
    parser.add_argument("--no-neon-recording", action="store_true", help="save locally without starting/stopping a Companion recording")
    parser.add_argument("--record-gaze-overlay", action="store_true", help="also save Neon_Scene_Gaze.mp4 with the red gaze circle")
    parser.add_argument("--neon-offset-interval", type=float, default=60,
                        help="seconds between Neon phone-clock offset checks saved for neon_sync.py")
    parser.add_argument("--cyton-port", help="connect directly through BrainFlow, e.g. COM3; otherwise consume existing EEG LSL")
    parser.add_argument("--board-id", type=int, default=0, help="BrainFlow board ID: 0 Cyton, 2 Cyton Daisy")
    parser.add_argument("--no-external-lsl", action="store_true", help="do not record streams from other applications")
    parser.add_argument("--lsl-name", action="append", help="record external streams whose names contain this text; repeatable")
    parser.add_argument("--discovery-timeout", type=float, default=10)
    parser.add_argument("--stall-timeout", type=float, default=15)
    parser.add_argument("--window", type=float, default=10, help="EEG preview history in seconds")
    args = parser.parse_args(argv)
    try:
        args.neon_address, args.neon_port = connection_settings(
            args.network_config, args.neon_address, args.neon_port)
    except ValueError as exc:
        parser.error(str(exc))
    if args.gopro_count < 1 or args.gopro_count > 16:
        parser.error("--gopro-count must be between 1 and 16")
    if args.duration < 0 or not math.isfinite(args.duration):
        parser.error("--duration must be finite and nonnegative")
    if args.gopro_nodes is not None:
        try:
            args.node_list, args.node_preview_port = load_nodes(args.gopro_nodes)
        except (OSError, ValueError) as exc:
            parser.error(f"--gopro-nodes: {exc}")
    for name in ("gopro_fps", "neon_fps", "window", "discovery_timeout", "stall_timeout", "neon_offset_interval"):
        if not math.isfinite(getattr(args, name)) or getattr(args, name) <= 0:
            parser.error(f"--{name.replace('_', '-')} must be finite and positive")
    if not 1 <= args.base_port <= 65536 - args.gopro_count or not 1 <= args.neon_port <= 65535:
        parser.error("port numbers must be in 1..65535")
    if args.manual_gopro_recording and not args.view:
        parser.error("--manual-gopro-recording needs --view for the recording buttons")
    return args


def main(argv=None):
    args = parse_args(argv)
    required = ["cv2"] if args.simulate or not args.no_gopro or not args.no_neon else []
    if args.view:
        required.append("matplotlib.pyplot")
    if not args.simulate:
        if not args.no_neon:
            required.append("pupil_labs.realtime_api.simple")
        if args.cyton_port:
            required.append("brainflow.board_shim")
    for module in required:
        try:
            importlib.import_module(module)
        except ImportError as exc:
            print(f"Missing dependency: {exc}. Install requirements-session.txt")
            return 2
    session = Session(args)
    previous = signal.signal(signal.SIGINT, lambda *_: session.request_stop())
    try:
        print(f"Session folder: {session.path}\nPress Ctrl+C to stop and finalize files.", flush=True)
        session.marker("SESSION_START")
        if args.simulate:
            session.gopro_targets = {f"GoPro_{i+1}" for i in range(args.gopro_count)}
            session.spawn("Simulation", simulation_worker, session)
        else:
            # Node frame clocks arrive over LSL; record them even when other streams are excluded.
            if not args.no_external_lsl or args.gopro_nodes is not None:
                session.spawn("External LSL", external_lsl_worker, session)
            if args.cyton_port:
                session.spawn("Cyton", cyton_worker, session)
            else:
                session.set_status("Cyton", "Waiting for EEG LSL from OpenBCI GUI")
            if not args.no_neon:
                session.spawn("Neon", neon_worker, session)
            if args.gopro_nodes is not None:
                session.gopro_targets = {f"GoPro_{i+1}" for i in range(len(args.node_list))}
                with session.lock:
                    session.manifest["gopro_transport"] = "raspberry_pi_nodes"
                    session.manifest["gopro_nodes"] = []
                for i, node in enumerate(args.node_list):
                    session.spawn(f"GoPro_{i+1}", gopro_node_worker, session, node, i)
            elif not args.no_gopro:
                from gopro_control import discover_usb_cameras
                cameras = sorted(discover_usb_cameras(), key=lambda c: (str(c.info.get("serial_number", "")), c.base_url))
                session.gopro_targets = {f"GoPro_{i+1}" for i in range(len(cameras))}
                if len(cameras) != args.gopro_count:
                    print(f"Expected {args.gopro_count} GoPros, found {len(cameras)}; recording connected cameras.", flush=True)
                for i in range(len(cameras), args.gopro_count):
                    session.set_status(f"GoPro_{i+1}", "Not connected")
                # Every discovered camera is saved, even if more than the expected count.
                for i, camera in enumerate(cameras):
                    session.spawn(f"GoPro_{i+1}", gopro_worker, session, camera, i)
        deadline = time.monotonic() + args.duration if args.duration else float("inf")
        if args.view:
            run_view(session, deadline)
        else:
            while not session.stop.wait(.2) and time.monotonic() < deadline:
                pass
    except Exception as exc:
        session.fail("Session", exc)
        traceback.print_exc()
    finally:
        print("Stopping acquisition and finalizing recordings...", flush=True)
        try:
            session.close()
        finally:
            signal.signal(signal.SIGINT, previous)
    return 1 if session.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
