"""Put the Neon Companion's own recording on a session's LSL clock, after the session.

    python scripts/neon_sync.py recordings/SESSION NEON_FOLDER [--register-scene]
    python scripts/neon_sync.py --latest NEON_FOLDER

NEON_FOLDER is one recording from a Pupil Cloud "Timeseries Data" download, a
Neon Player export, or a native recording copied off the phone (Documents/Neon
Export). The phone keeps recording at full quality while the patient walks
around; Wi-Fi drops during the session only affect the live stream.

The recorder checks the phone-to-PC clock offset every minute (Neon_ClockOffset
in the XDF). Every phone timestamp is mapped with a running median of those
checks, so phone clock drift over hours is followed. Sessions without those
checks fall back to the minimum delay of the live gaze stream, which includes
the smallest Wi-Fi delay (typically a few ms). Two independent checks are
reported: live gaze must not arrive before it was measured, and events sent to
the phone should land a little after their XDF markers.

Outputs go to SESSION/neon_companion/ (numbered if it exists): every CSV with
added "... [lsl s]" columns next to its "... [ns]" timestamps, scene-video frame
tables in the recorder's frames.csv format, and neon_sync.json. Original files
are never changed. --register-scene also copies the scene video into raw/ so the
calibration and combined-video tools can use it.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import shutil
from pathlib import Path

import numpy as np

from clock_fit import ClockMap
from session_layout import manifest_path, raw_file, session_root, update_manifest
from session_lock import locked_session

NS_COLUMN = re.compile(r"^(.*)\[ns\]\s*$", re.IGNORECASE)
CHUNK_ROWS = 100000


def _channel(stream, label, default):
    try:
        channels = stream["info"]["desc"][0]["channels"][0]["channel"]
        labels = [c["label"][0] for c in channels]
        return labels.index(label)
    except (KeyError, IndexError, TypeError, ValueError):
        return default


class PhoneClock(ClockMap):
    """Map phone Unix seconds to session LSL seconds: lsl = phone + offset(phone)."""

    def __init__(self, phone_points, offsets, method, notes, **kwargs):
        try:
            super().__init__(phone_points, offsets, method=method, notes=notes, **kwargs)
        except ValueError as exc:
            raise ValueError("Unusable phone clock measurements") from exc

    @property
    def phone(self):
        return self.source

    def report(self):
        data = super().report()
        data["first_phone_unix"] = data.pop("first_source")
        data["last_phone_unix"] = data.pop("last_source")
        return data


def phone_clock(streams):
    """Build the mapping from the recorded offset checks, or else from live gaze."""
    checks = next((s for s in streams if s["info"]["name"][0] == "Neon_ClockOffset"), None)
    if checks is not None and len(checks["time_stamps"]) >= 2:
        values = np.asarray(checks["time_series"], dtype=float)
        lsl_minus_phone = values[:, _channel(checks, "lsl_minus_phone", 0)]
        trips = values[:, _channel(checks, "round_trip_min", 3)]
        measured_at = np.asarray(checks["time_stamps"], dtype=float)
        cmap = ClockMap.from_measurements(
            measured_at, lsl_minus_phone, axis="target", round_trips=trips, window=5,
            method="Neon time-echo offset checks (RTT-filtered, Theil-Sen drift + running median of 5)",
        )
        notes = {"offset_check_spread_ms": round(cmap.spread_ms, 3),
                 "median_round_trip_ms": cmap.median_rtt_ms,
                 "rtt_filtered": cmap.rtt_filtered}
        return PhoneClock(cmap.source, cmap.offset, cmap.method, notes, slope=cmap.slope,
                          spread_ms=cmap.spread_ms, rtt_filtered=cmap.rtt_filtered,
                          median_rtt_ms=cmap.median_rtt_ms, raw_count=cmap.raw_count)
    gaze = next((s for s in streams if s["info"]["name"][0] == "Neon_Gaze"), None)
    if gaze is None or len(gaze["time_stamps"]) < 10:
        raise ValueError("Session has neither Neon_ClockOffset checks nor live Neon gaze to map the phone clock")
    phone = np.asarray(gaze["time_series"], dtype=float)[:, _channel(gaze, "source_unix_seconds", 3)]
    receipt = np.asarray(gaze["time_stamps"], dtype=float)
    keep = np.isfinite(phone)
    phone, delay = phone[keep], (receipt - phone)[keep]
    bins = np.floor((phone - phone[0]) / 10).astype(int)
    centers, floors = [], []
    for b in np.unique(bins):
        inside = bins == b
        idx = np.flatnonzero(inside)
        min_pos = idx[int(np.argmin(delay[inside]))]
        centers.append(float(phone[min_pos]))
        floors.append(float(delay[min_pos]))
    cmap = ClockMap.from_measurements(
        centers, floors, axis="source", window=5,
        method="Minimum delay of live gaze in 10 s windows (fallback)",
    )
    return PhoneClock(cmap.source, cmap.offset, cmap.method,
                      {"bias": "includes the smallest Wi-Fi delivery delay, typically a few ms"},
                      slope=cmap.slope, spread_ms=cmap.spread_ms, raw_count=cmap.raw_count)


def cross_checks(clock, streams, events):
    report = {}
    gaze = next((s for s in streams if s["info"]["name"][0] == "Neon_Gaze"), None)
    if gaze is not None and len(gaze["time_stamps"]):
        phone = np.asarray(gaze["time_series"], dtype=float)[:, _channel(gaze, "source_unix_seconds", 3)]
        keep = np.isfinite(phone)
        latency = (np.asarray(gaze["time_stamps"], dtype=float)[keep] - clock(phone[keep])) * 1000
        report["live_gaze_delivery_ms"] = {
            "p1": round(float(np.percentile(latency, 1)), 2), "median": round(float(np.median(latency)), 2),
            "p99": round(float(np.percentile(latency, 99)), 2),
            "check": "p1 should be >= about -2 ms: gaze cannot arrive before the phone measured it"}
        if report["live_gaze_delivery_ms"]["p1"] < -5:
            report["warning"] = "Mapped phone times are later than live gaze arrival; check the offset measurements"
    markers = next((s for s in streams if s["info"]["name"][0] == "Session_Events"), None)
    if markers is not None and events:
        labels = [str(v[0]) for v in markers["time_series"]]
        stamps = np.asarray(markers["time_stamps"], dtype=float)
        phone_names = [name for name, _ in events]
        deltas = []
        for name, phone_seconds in events:
            if phone_names.count(name) == 1 and labels.count(name) == 1:
                deltas.append((float(clock([phone_seconds])[0]) - stamps[labels.index(name)]) * 1000)
        if deltas:
            report["events_sent_to_phone_ms"] = {
                "matched": len(deltas), "median": round(float(np.median(deltas)), 2),
                "min": round(float(np.min(deltas)), 2), "max": round(float(np.max(deltas)), 2),
                "check": "phone stamps events on receipt: expect small positive values (send delay)"}
    return report


def _output_folder(root):
    folder, index = root / "neon_companion", 1
    while folder.exists():
        index += 1
        folder = root / f"neon_companion_{index}"
    return folder


def convert_csv(source, target, clock):
    """Copy a CSV, adding '<name>[lsl s]' after every '<name>[ns]' column; rows streamed in chunks."""
    with source.open(newline="", encoding="utf-8-sig") as infile:
        reader = csv.reader(infile)
        header = next(reader, None)
        if header is None:
            return None
        columns = [(i, NS_COLUMN.match(h).group(1)) for i, h in enumerate(header) if NS_COLUMN.match(h)]
        if not columns:
            return None
        order, names = [], []
        for i, name in enumerate(header):
            order.append(("copy", i))
            names.append(name)
            for k, prefix in columns:
                if k == i:
                    order.append(("lsl", i))
                    names.append(prefix + "[lsl s]")
        count = 0
        with target.open("w", newline="", encoding="utf-8") as outfile:
            writer = csv.writer(outfile)
            writer.writerow(names)
            while chunk := [row for _, row in zip(range(CHUNK_ROWS), reader)]:
                mapped = {}
                for k, _ in columns:
                    values = np.array([float(r[k]) if k < len(r) and r[k] != "" else np.nan for r in chunk])
                    mapped[k] = clock(values / 1e9)
                def cell(kind, i, row, j):
                    if kind == "copy":
                        return row[i] if i < len(row) else ""
                    value = mapped[i][j]
                    return f"{value:.9f}" if np.isfinite(value) else ""

                for j, row in enumerate(chunk):
                    writer.writerow([cell(kind, i, row, j) for kind, i in order])
                count += len(chunk)
    return {"file": target.name, "rows": count, "timestamp_columns": [header[k] for k, _ in columns]}


def write_frames(target, phone_ns, clock):
    stamps = clock(np.asarray(phone_ns, dtype=float) / 1e9)
    if not np.isfinite(stamps).all() or np.any(np.diff(stamps) <= 0):
        raise ValueError(f"{target.name}: scene timestamps must increase")
    with target.open("w", newline="", encoding="utf-8") as file:
        rows = csv.writer(file)
        rows.writerow(["frame_index", "lsl_timestamp", "source_unix_seconds"])
        for i, (stamp, ns) in enumerate(zip(stamps, phone_ns)):
            rows.writerow([i, f"{stamp:.9f}", f"{int(ns) / 1e9:.9f}"])
    return stamps


def scene_videos(folder):
    """(video path, phone ns per frame) for Cloud/Neon Player exports and native recordings."""
    found = []
    for table, preferred in (("world_timestamps.csv", "world.mp4"), ("scene_timestamps.csv", "scene.mp4")):
        if (folder / table).exists():
            videos = [folder / preferred] if (folder / preferred).exists() else sorted(folder.glob("*.mp4"))
            if len(videos) == 1:
                with (folder / table).open(newline="", encoding="utf-8-sig") as file:
                    reader = csv.DictReader(file)
                    column = next(c for c in reader.fieldnames if c.strip().lower() == "timestamp [ns]")
                    found.append((videos[0], np.array([int(r[column]) for r in reader], dtype=np.int64)))
            return found
    for time_file in sorted(folder.glob("Neon Scene Camera v1 ps*.time")):
        video = time_file.with_suffix(".mp4")
        if video.exists():
            found.append((video, np.fromfile(time_file, dtype="<i8")))
    return found


def native_events(folder):
    names, times = folder / "event.txt", folder / "event.time"
    if not (names.exists() and times.exists()):
        return []
    labels = names.read_text(encoding="utf-8").splitlines()
    stamps = np.fromfile(times, dtype="<i8")
    return list(zip(labels[:len(stamps)], stamps.tolist()))


def csv_events(folder):
    path = folder / "events.csv"
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8-sig") as file:
        return [(row["name"], int(row["timestamp [ns]"])) for row in csv.DictReader(file)]


def count_packets(video):
    import av
    with av.open(str(video)) as container:
        stream = container.streams.video[0]
        return sum(1 for packet in container.demux(stream) if packet.size)


@locked_session
def sync_neon(folder, neon_folder, register_scene=False):
    import pyxdf
    root = session_root(folder).resolve()
    neon_folder = Path(neon_folder).resolve()
    manifest = json.loads(manifest_path(root).read_text(encoding="utf-8"))
    if not manifest.get("finished"):
        raise ValueError("Stop the session before syncing the Neon recording")
    source = raw_file(root, "streams.xdf")
    streams, _ = pyxdf.load_xdf(str(source), synchronize_clocks=False, dejitter_timestamps=False)
    clock = phone_clock(streams)
    events = csv_events(neon_folder) or native_events(neon_folder)
    report = {"session": root.name, "neon_folder": str(neon_folder), "clock": clock.report(),
              "checks": cross_checks(clock, streams, [(n, ns / 1e9) for n, ns in events]),
              "files": [], "scene_videos": []}
    output = _output_folder(root)
    output.mkdir()
    registered, copied = [], []
    try:
        for path in sorted(neon_folder.glob("*.csv")):
            converted = convert_csv(path, output / path.name, clock)
            if converted:
                report["files"].append(converted)
        for path in sorted(neon_folder.glob("*.time")):
            stamps = np.fromfile(path, dtype="<i8")
            target = output / (path.stem + ".lsl.csv")
            with target.open("w", newline="", encoding="utf-8") as file:
                rows = csv.writer(file)
                rows.writerow(["index", "timestamp [ns]", "timestamp [lsl s]"])
                for i, (ns, lsl) in enumerate(zip(stamps, clock(stamps / 1e9))):
                    rows.writerow([i, int(ns), f"{lsl:.9f}"])
            report["files"].append({"file": target.name, "rows": len(stamps), "source": path.name})
        if events and not (neon_folder / "events.csv").exists():
            with (output / "events.csv").open("w", newline="", encoding="utf-8") as file:
                rows = csv.writer(file)
                rows.writerow(["name", "timestamp [ns]", "timestamp [lsl s]"])
                for name, ns in events:
                    rows.writerow([name, ns, f"{clock([ns / 1e9])[0]:.9f}"])
            report["files"].append({"file": "events.csv", "rows": len(events)})
        videos = []
        for index, (video, phone_ns) in enumerate(scene_videos(neon_folder)):
            suffix = "" if index == 0 else f"_{index + 1}"
            frames_csv = output / f"Neon_Companion_Scene{suffix}.frames.csv"
            stamps = write_frames(frames_csv, phone_ns, clock)
            entry = {"source_video": video.name, "frames_csv": frames_csv.name, "frames": len(stamps),
                     "first_lsl": float(stamps[0]), "last_lsl": float(stamps[-1])}
            report["scene_videos"].append(entry)
            videos.append((video, frames_csv, stamps, suffix))
        coverage = report["clock"]
        if report["scene_videos"] or report["files"]:
            report["note"] = ("Phone times outside the offset checks "
                              f"({coverage['first_phone_unix']:.0f}-{coverage['last_phone_unix']:.0f} Unix s) "
                              "extrapolate along the fitted linear drift slope")
        if register_scene:
            for video, frames_csv, stamps, suffix in videos:
                packets = count_packets(video)
                if packets != len(stamps):
                    raise ValueError(f"{video.name}: {packets} video frames but {len(stamps)} timestamps")
                name = f"Neon_Companion_Scene{suffix}"
                destination = raw_file(root, name + ".mp4")
                if destination.exists() or destination.with_suffix(".frames.csv").exists():
                    raise FileExistsError(f"{destination.name} already exists in raw/")
                copied += [destination, destination.with_suffix(".frames.csv")]
                shutil.copy2(video, destination)
                shutil.copy2(frames_csv, destination.with_suffix(".frames.csv"))
                period = float(np.median(np.diff(stamps))) if len(stamps) > 1 else 1 / 30
                registered.append({"name": name, "file": destination.name, "frame_times": destination.with_suffix(".frames.csv").name,
                                   "fps": round(1 / period, 3), "frames": len(stamps), "camera_slot": "Neon (phone recording)",
                                   "frame_clock_in_xdf": False, "source": "Neon Companion recording",
                                   "timing": {"method": clock.method, "source_video": video.name}})
            report["registered_videos"] = [v["file"] for v in registered]
        with source.open("rb") as file:
            report["session_xdf_sha256"] = hashlib.file_digest(file, "sha256").hexdigest()
        (output / "neon_sync.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    except BaseException:
        shutil.rmtree(output, ignore_errors=True)
        for path in copied:
            path.unlink(missing_ok=True)
        raise

    def record(manifest):
        manifest.setdefault("neon_sync", []).append({"folder": output.name, "neon_folder": str(neon_folder),
                                                     "method": clock.method})
        if register_scene:
            manifest.setdefault("videos", []).extend(registered)
    update_manifest(root, record)
    return output, report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="+", type=Path, metavar="PATH",
                        help="SESSION NEON_FOLDER, or only NEON_FOLDER with --latest")
    parser.add_argument("--latest", action="store_true", help="use the newest session in recordings/")
    parser.add_argument("--register-scene", action="store_true",
                        help="also copy the phone's scene video into raw/ for calibration and the combined video")
    args = parser.parse_args(argv)
    if len(args.paths) != (1 if args.latest else 2):
        parser.error("give SESSION NEON_FOLDER, or --latest NEON_FOLDER")
    from ingest_nodes import latest_session
    session, neon_folder = (latest_session(), args.paths[0]) if args.latest else args.paths
    print(f"Session: {session}", flush=True)
    try:
        output, report = sync_neon(session, neon_folder, args.register_scene)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"Neon sync failed: {exc}\n")
    clock = report["clock"]
    print(f"Saved {output}: {len(report['files'])} tables, {len(report['scene_videos'])} scene frame tables")
    print(f"Clock: {clock['method']}; {clock['measurements']} measurements; drift {clock['drift_ppm']} ppm")
    for name, check in report["checks"].items():
        print(f"{name}: {check}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
