"""Collect Raspberry Pi node recordings into a session and put them on its clock.

    python scripts/ingest_nodes.py recordings/SESSION              # download over the network
    python scripts/ingest_nodes.py recordings/SESSION --from-dir E:/  # files copied off SD cards
    python scripts/ingest_nodes.py --latest

For each node the saved MPEG-TS segments are joined and remuxed to MP4 without
re-encoding. Every frame gets a session LSL timestamp from three measurements:
the camera's own frame clock (PTS), its arrival on the node (smoothed with the
minimum-delay envelope to remove Pi scheduling jitter), and the node-to-laptop
clock offsets recorded in the session XDF (LSL offsets, or the laptop's HTTP
clock pings when LSL was unavailable). The fixed camera/USB delay that remains
is what the flash calibration measures. Exports then run as after a normal session.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import math
import shutil
import tempfile
from pathlib import Path

import numpy as np
from clock_fit import ClockMap, resolve_clock_times, rolling
from session_layout import (
    PACKAGE_ROOT,
    manifest_path,
    raw_directory,
    raw_file,
    session_root,
    update_manifest,
)
from session_lock import locked_session
from ts_frames import PTS_HZ, PTS_WRAP

ENVELOPE_FRAMES = 151      # ~5 s at 30 fps for short segments
ENVELOPE_BLOCK_SECONDS = 15.0  # block width for long-segment drift-aware lower envelope
LONG_SEGMENT_FRAMES = 1800     # ~60 s at 30 fps
DISCONTINUITY_SECONDS = 2  # camera clock jumps larger than this start a new timing segment


class ConcatReader(io.RawIOBase):
    """Read saved segments as the single byte stream the camera sent."""

    def __init__(self, paths):
        self.paths = [Path(p) for p in paths]
        self.sizes = [p.stat().st_size for p in self.paths]
        self.starts = np.cumsum([0] + self.sizes[:-1]).tolist()
        self.total = sum(self.sizes)
        self.position = 0
        self.file = None
        self.index = -1

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=io.SEEK_SET):
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self.position, io.SEEK_END: self.total}[whence]
        self.position = max(0, base + offset)
        return self.position

    def readinto(self, buffer):
        if self.position >= self.total:
            return 0
        index = int(np.searchsorted(self.starts, self.position, side="right")) - 1
        if index != self.index:
            if self.file is not None:
                self.file.close()
            self.file, self.index = self.paths[index].open("rb"), index
        self.file.seek(self.position - self.starts[index])
        count = self.file.readinto(memoryview(buffer)[:min(len(buffer), self.starts[index] + self.sizes[index] - self.position)])
        self.position += count
        return count

    def close(self):
        if self.file is not None:
            self.file.close()
        super().close()


def read_node_frames(path):
    """Frame log rows; a final row cut off by power loss is ignored."""
    pts, arrival = [], []
    with Path(path).open(newline="", encoding="utf-8") as file:
        reader = csv.DictReader(file)
        for expected, row in enumerate(reader):
            try:
                index, value, when = int(row["frame_index"]), int(row["pts_ticks"]), float(row["arrival_node_clock"])
            except (KeyError, TypeError, ValueError):
                break
            if index != expected:
                raise ValueError(f"{path}: frame log indices must be consecutive")
            pts.append(value)
            arrival.append(when)
    return np.asarray(pts, dtype=np.int64), np.asarray(arrival, dtype=float)


def remux(segments, output, log_pts, log_arrival):
    """Copy video packets from the first keyframe into MP4; return per-packet timing."""
    import av
    packets = []  # (camera_pts_ticks, node_arrival, mp4_pts)
    reader = ConcatReader(segments)
    try:
        source = av.open(reader, format="mpegts")
        try:
            stream = source.streams.video[0]
            target = av.open(str(output), "w", format="mp4")
            try:
                copy = target.add_stream_from_template(stream)
                started = False
                cursor = 0
                shift = 0
                last = None  # (dts after shift, camera ticks, arrival)
                skipped = unmatched = discontinuities = 0
                previous_raw = None
                for packet in source.demux(stream):
                    if packet.dts is None or packet.pts is None:
                        continue
                    if not started and not packet.is_keyframe:
                        skipped += 1
                        continue
                    started = True
                    # Match the frame log in stream order by the 33-bit camera PTS.
                    # Try a tight local window first, then widen on a miss so a
                    # multi-second burst of corrupt/dropped TS packets cannot
                    # permanently desync the cursor for the rest of a long recording.
                    ticks, when = None, math.nan
                    target_pts = packet.pts % PTS_WRAP
                    for limit in (cursor + 60, cursor + 600):
                        for j in range(cursor, min(limit, len(log_pts))):
                            if log_pts[j] % PTS_WRAP == target_pts:
                                ticks, when, cursor = int(log_pts[j]), float(log_arrival[j]), j + 1
                                break
                        if ticks is not None:
                            break
                    if ticks is None:
                        unmatched += 1
                        ticks = (packets[-1][0] + packet.pts - previous_raw[0]) if packets else int(packet.pts)
                    raw_pts, raw_dts = int(packet.pts), int(packet.dts)
                    dts = raw_dts + shift
                    if last is not None and (dts <= last[0] or dts - last[0] > DISCONTINUITY_SECONDS * PTS_HZ):
                        # Camera restart or clock jump: rebase so MP4 time keeps increasing,
                        # spanning the real gap measured on the node clock when known.
                        gap = when - last[2] if math.isfinite(when) and math.isfinite(last[2]) else 0
                        step = max(round(gap * PTS_HZ), 1)
                        shift = last[0] + step - raw_dts
                        dts = raw_dts + shift
                        discontinuities += 1
                    packet.pts, packet.dts = raw_pts + shift, dts
                    packets.append((ticks, when, raw_pts + shift))
                    previous_raw = (raw_pts, raw_dts)
                    last = (dts, ticks, when)
                    packet.stream = copy
                    target.mux(packet)
            finally:
                target.close()
        finally:
            source.close()
    finally:
        reader.close()
    if not packets:
        raise ValueError("No decodable video (no keyframe) in the node recording")
    return np.asarray(packets, dtype=float), {"skipped_before_keyframe": skipped,
                                              "unmatched_packets": unmatched, "discontinuities": discontinuities}


def node_times(camera_ticks, arrival):
    """Node-clock time for frames in presentation order: camera clock plus minimum-delay envelope.

    A camera restart resets its clock, so timing segments split wherever the
    camera clock steps backwards or jumps forward by more than a couple of seconds.
    On long segments (>= ~60 s), block minima over 15 s windows are smoothed with
    a Theil-Sen detrended running median (~75 s bandwidth) so multi-second USB or
    encoder buffering surges do not warp the camera's 90 kHz frame spacing while
    slow crystal drift between the GoPro and Pi is still followed.
    """
    seconds = camera_ticks / PTS_HZ
    times = np.full(len(seconds), math.nan)
    steps = np.diff(seconds)
    breaks = np.flatnonzero((steps <= 0) | (steps > DISCONTINUITY_SECONDS)) + 1
    jitter = []
    for part in np.split(np.arange(len(seconds)), breaks):
        part_sec = seconds[part]
        delay = arrival[part] - part_sec
        known = np.isfinite(delay)
        if not known.any():
            raise ValueError("A camera timing segment has no node arrival times")
        if len(part) >= LONG_SEGMENT_FRAMES and (part_sec[-1] - part_sec[0]) >= 3 * ENVELOPE_BLOCK_SECONDS:
            bins = np.floor((part_sec - part_sec[0]) / ENVELOPE_BLOCK_SECONDS).astype(int)
            centers, floors = [], []
            for b in np.unique(bins):
                inside = (bins == b) & known
                if np.any(inside):
                    idx = np.flatnonzero(inside)
                    min_pos = idx[int(np.argmin(delay[inside]))]
                    centers.append(float(part_sec[min_pos]))
                    floors.append(float(delay[min_pos]))
            if len(centers) >= 3:
                env_map = ClockMap.from_measurements(centers, floors, axis="source", window=5)
                smooth = env_map.offset_at(part_sec)
            else:
                smooth = np.full(len(part), float(np.min(delay[known])))
        else:
            filled = np.where(known, delay, np.inf)
            window = min(ENVELOPE_FRAMES, len(part) | 1)
            floor = rolling(filled, window, np.min)
            floor = np.where(np.isfinite(floor), floor, np.min(delay[known]))
            smooth = rolling(floor, window, np.mean)
        times[part] = part_sec + smooth
        jitter.append((delay - smooth)[known])
    jitter = np.concatenate(jitter)
    return times, {"timing_segments": len(breaks) + 1,
                   "arrival_jitter_ms": {"median": round(float(np.median(jitter)) * 1000, 3),
                                         "p95": round(float(np.percentile(jitter, 95)) * 1000, 3),
                                         "max": round(float(jitter.max()) * 1000, 3)}}


def clock_points(streams, node, slot, recording_id):
    """Laptop-minus-node offsets measured during the session: LSL first, else clock pings."""
    lsl = next((s for s in streams if f"gopro-node-{node}-{recording_id}" == s["info"].get("source_id", [""])[0]), None)
    if lsl is not None and len(lsl.get("clock_values", [])) >= 3:
        offsets = np.asarray(lsl["clock_values"], dtype=float)
        sender_times = resolve_clock_times(lsl["clock_times"], offsets, lsl.get("time_stamps", []))
        return (sender_times, offsets, None, "source", "LSL clock offsets of the node frame stream")
    ping = next((s for s in streams if s["info"]["name"][0] == f"{slot}_NodeClock"), None)
    if ping is not None and len(ping["time_stamps"]) >= 2:
        values = np.asarray(ping["time_series"], dtype=float)
        trips = values[:, 1] if values.ndim == 2 and values.shape[1] >= 2 else None
        return (np.asarray(ping["time_stamps"], dtype=float), values[:, 0], trips, "target",
                "Laptop HTTP/UDP clock pings (fastest of 8 every 10 s)")
    raise ValueError(f"{slot}: no node clock measurements in the session XDF; cannot place frames on the session clock")


def laptop_times(node_clock, measured_at, offsets, round_trips=None, axis="target"):
    """Map node-clock times with RTT-filtered, Theil-Sen detrended smoothed offsets."""
    try:
        clock_map = ClockMap.from_measurements(measured_at, offsets, axis=axis, round_trips=round_trips)
    except ValueError as exc:
        if "backwards" in str(exc):
            raise ValueError("Node clock measurements go backwards; was the node restarted mid-session?") from exc
        raise
    mapped = clock_map(node_clock)
    info = {"measurements": len(clock_map.source), "raw_measurements": clock_map.raw_count,
            "rtt_filtered": clock_map.rtt_filtered, "drift_ppm": round(clock_map.drift_ppm, 3),
            "offset_spread_ms": round(clock_map.spread_ms, 3),
            "first_measurement": clock_map.target_first, "last_measurement": clock_map.target_last}
    if clock_map.median_rtt_ms is not None:
        info["median_round_trip_ms"] = clock_map.median_rtt_ms
    return mapped, info, clock_map


def collect_files(node_entry, destination, from_dir=None):
    """Copy (from a folder) or download (from the node) one recording, resuming partial files."""
    recording_id = node_entry["recording_id"]
    destination.mkdir(parents=True, exist_ok=True)
    if from_dir is not None:
        matches = [p.parent for p in Path(from_dir).rglob("node.json") if p.parent.name == recording_id]
        if not matches:
            raise FileNotFoundError(f"{recording_id} not found under {from_dir}")
        for item in sorted(matches[0].iterdir()):
            if item.is_file() and not item.name.endswith(".tmp"):
                target = destination / item.name
                if not target.exists() or target.stat().st_size != item.stat().st_size:
                    shutil.copy2(item, target)
        return "copied from " + str(matches[0])
    from node_client import NodeClient
    client = NodeClient(node_entry["address"], node_entry.get("port", 8000), timeout=10)
    listing = next((r for r in client.recordings() if r["id"] == recording_id), None)
    if listing is None:
        raise FileNotFoundError(f"{recording_id} is not on node {node_entry['node']}")
    if listing.get("active"):
        # The session has finished, so its Stop request was lost (e.g. Wi-Fi). Stop it now.
        print(f"  {recording_id} was still recording; stopping it", flush=True)
        client.stop()
        listing = next(r for r in client.recordings() if r["id"] == recording_id)
    for item in listing["files"]:
        size = item["bytes"]
        print(f"  {item['name']}: {size/1e9:.2f} GB", flush=True)
        target = destination / item["name"]
        if item["name"] in ("node.json", "frames.csv"):
            target.unlink(missing_ok=True)  # small; always refresh
        client.download(recording_id, item["name"], target, size)
    return f"downloaded from {node_entry['address']}"


def ingest_node(root, node_entry, streams, from_dir=None, verify=False):
    import cv2
    slot, node, recording_id = node_entry["slot"], node_entry["node"], node_entry["recording_id"]
    folder = raw_directory(root) / "nodes" / recording_id
    origin = collect_files(node_entry, folder, from_dir)
    meta = json.loads((folder / "node.json").read_text(encoding="utf-8"))
    segments = [folder / s["file"] for s in meta["segments"]]
    missing = [s.name for s in segments if not s.exists()]
    if missing:
        raise FileNotFoundError(f"{recording_id}: missing segments {missing}")
    log_pts, log_arrival = read_node_frames(folder / "frames.csv")
    name = f"{slot}_{node}"
    video_name = name + ".mp4"
    with tempfile.TemporaryDirectory(dir=raw_directory(root), prefix=".ingest_") as scratch:
        temporary = Path(scratch) / video_name
        timing, remux_report = remux(segments, temporary, log_pts, log_arrival)
        order = np.argsort(timing[:, 2], kind="stable")  # presentation order in the MP4
        ticks, arrival = timing[order, 0], timing[order, 1]
        node_clock, envelope = node_times(ticks, arrival)
        measured_at, offsets, round_trips, axis, source = clock_points(streams, node, slot, recording_id)
        stamps, mapping, clock_map = laptop_times(node_clock, measured_at, offsets,
                                                  round_trips=round_trips, axis=axis)
        if not np.isfinite(stamps).all() or np.any(np.diff(stamps) <= 0):
            raise ValueError(f"{name}: mapped frame times are not strictly increasing")
        arrival_lsl = np.where(np.isfinite(arrival), clock_map(np.where(np.isfinite(arrival), arrival, 0.0)), math.nan)
        capture = cv2.VideoCapture(str(temporary))
        listed = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
        decoded = None
        stream_stats = meta.get("stream_stats") or {}
        if verify or stream_stats.get("continuity_errors") or stream_stats.get("transport_errors"):
            decoded = 0
            while capture.grab():
                decoded += 1
        capture.release()
        if listed != len(stamps) or (decoded is not None and decoded != len(stamps)):
            raise ValueError(f"{name}: MP4 has {decoded if decoded is not None else listed} frames "
                             f"but {len(stamps)} timed packets")
        csv_path = Path(scratch) / (name + ".frames.csv")
        with csv_path.open("w", newline="", encoding="utf-8") as file:
            rows = csv.writer(file)
            rows.writerow(["frame_index", "lsl_timestamp", "source_unix_seconds", "camera_pts_seconds",
                           "node_clock_seconds", "arrival_lsl_timestamp"])
            for i in range(len(stamps)):
                rows.writerow([i, f"{stamps[i]:.9f}", "", f"{ticks[i] / PTS_HZ:.6f}", f"{node_clock[i]:.9f}",
                               "" if not math.isfinite(arrival_lsl[i]) else f"{arrival_lsl[i]:.9f}"])
        destination = raw_file(root, video_name)
        if destination.exists() or destination.with_suffix(".frames.csv").exists():
            raise FileExistsError(f"{destination.name} already exists; this node was already ingested")
        shutil.move(str(temporary), destination)
        shutil.move(str(csv_path), destination.with_suffix(".frames.csv"))
    period = float(np.median(np.diff(ticks))) / PTS_HZ if len(ticks) > 1 else 1 / 30
    coverage = {"frames_before_first_measurement_s": round(max(0., mapping["first_measurement"] - stamps[0]), 1),
                "frames_after_last_measurement_s": round(max(0., stamps[-1] - mapping["last_measurement"]), 1)}
    # Map per-node GPIO LED sync events from the Pi's clock onto the session LSL clock.
    led_flashes = []
    for ev in meta.get("led_flashes", []):
        node_t = ev.get("node_clock")
        if node_t is None or not math.isfinite(float(node_t)):
            continue
        mapped_t = float(clock_map([float(node_t)])[0])
        led_flashes.append({
            "burst": ev["burst"],
            "phase": ev["phase"],
            "lsl_timestamp": mapped_t,
            "node_clock": float(node_t),
            "trigger": ev.get("trigger", "auto"),
            "gpio": ev.get("gpio"),
            "uncertainty_s": ev.get("uncertainty_s", 0.0),
        })
    led_roi = node_entry.get("led_roi") or meta.get("led_roi")
    video = {"name": name, "file": video_name, "frame_times": name + ".frames.csv", "fps": round(1 / period, 3),
             "frames": len(stamps), "camera_slot": slot, "camera": (meta.get("camera") or {}).get("label"),
             "node": node, "node_recording_id": recording_id, "frame_clock_in_xdf": False,
             "timing": {"method": "camera PTS + node minimum-delay envelope + node-to-laptop clock offsets",
                        "clock_source": source, **mapping, **envelope, **remux_report, **coverage,
                        "node_stream_stats": stream_stats, "files": origin,
                        "note": ("Fixed camera/USB delay remains; per-node GPIO LED calibration measures it"
                                 if led_flashes else "Fixed camera/USB delay remains; flash calibration measures it")}}
    if meta.get("led") is not None:
        video["led"] = meta["led"]
    if led_roi is not None:
        video["led_roi"] = list(led_roi)
    if node_entry.get("neon_reference"):
        video["neon_reference"] = True
    if led_flashes:
        video["led_flashes"] = led_flashes
    return video


def run_exports(root):
    """The exports a normal session runs on Stop, now that camera videos are present."""
    manifest = json.loads(manifest_path(root).read_text(encoding="utf-8"))
    calibrated = False
    has_led_flashes = any(v.get("led_flashes") for v in manifest.get("videos", []))
    if manifest.get("sync_flashes") or has_led_flashes:
        try:
            from calibrate_sync import calibrate_session
            calibrate_session(root, automatic=True)
            calibrated = True
            from sync_xdf import export_synced_xdf
            export_synced_xdf(root)
        except Exception as exc:
            print(f"Calibration/synced XDF export failed: {exc}", flush=True)
    try:
        from combine_videos import combine_session
        combine_session(root, require_calibration=calibrated)
    except Exception as exc:
        print(f"Combined video failed: {exc}", flush=True)


@locked_session
def ingest_session(folder, from_dir=None, verify=False, export=True):
    import pyxdf
    root = session_root(folder).resolve()
    manifest = json.loads(manifest_path(root).read_text(encoding="utf-8"))
    if not manifest.get("finished"):
        raise ValueError("Stop the session before ingesting node recordings")
    nodes = [n for n in manifest.get("gopro_nodes", []) if n.get("recording_id")]
    if not nodes:
        raise ValueError("This session has no started camera nodes")
    streams, _ = pyxdf.load_xdf(str(raw_file(root, "streams.xdf")), synchronize_clocks=False,
                                dejitter_timestamps=False)
    done = {v.get("node_recording_id") for v in manifest.get("videos", [])}
    results, failures = [], []
    for entry in nodes:
        if entry["recording_id"] in done:
            print(f"{entry['slot']}: already ingested", flush=True)
            continue
        print(f"{entry['slot']} ({entry['node']}): collecting {entry['recording_id']}", flush=True)
        try:
            video = ingest_node(root, entry, streams, from_dir, verify)
        except Exception as exc:
            failures.append({"slot": entry["slot"], "node": entry["node"], "error": str(exc)})
            print(f"{entry['slot']}: FAILED - {exc}", flush=True)
            continue
        timing = video["timing"]
        print(f"{entry['slot']}: {video['frames']} frames; clock from {timing['clock_source']}; "
              f"arrival jitter p95 {timing['arrival_jitter_ms']['p95']} ms", flush=True)
        results.append(video)

        def add(manifest, video=video):
            manifest.setdefault("videos", []).append(video)
            manifest["node_ingest_failures"] = [f for f in manifest.get("node_ingest_failures", [])
                                                if f["slot"] != video["camera_slot"]]
        update_manifest(root, add)
    if failures:
        update_manifest(root, lambda manifest: manifest.update(node_ingest_failures=failures))
    if export and results and not failures:
        run_exports(root)
    elif failures:
        print("Fix the failed nodes and run ingest again; exports run once every node is collected.", flush=True)
    return results, failures


def latest_session(base=PACKAGE_ROOT / "recordings"):
    sessions = sorted(p for p in Path(base).iterdir() if (p / "raw" / "session.json").is_file())
    if not sessions:
        raise FileNotFoundError(f"No sessions in {base}")
    return sessions[-1]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("session", type=Path, nargs="?")
    parser.add_argument("--latest", action="store_true", help="use the newest session in recordings/")
    parser.add_argument("--from-dir", type=Path, help="folder containing node recordings copied from SD cards")
    parser.add_argument("--verify", action="store_true", help="decode every frame to confirm the MP4 frame count")
    parser.add_argument("--no-export", action="store_true", help="skip calibration and combined-video export")
    args = parser.parse_args(argv)
    if args.latest == (args.session is not None):
        parser.error("give a session folder or --latest")
    folder = latest_session() if args.latest else args.session
    print(f"Session: {folder}", flush=True)
    _results, failures = ingest_session(folder, args.from_dir, args.verify, not args.no_export)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
