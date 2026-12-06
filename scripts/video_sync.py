"""Store measured video/flash correspondences and correct frame timestamps.

List references: python scripts/video_sync.py SESSION
Add a measured match:
  python scripts/video_sync.py SESSION --video GoPro_1_CLIP.mp4 --frame 123 --burst BURST --phase ON_1

Use at least two independently identified flashes per video, ideally distributed
throughout the recording. This module never guesses flash frames or accuracy.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
from pathlib import Path

from session_layout import calibration_path, manifest_path, raw_file, session_root
from session_lock import locked_session
from clock_fit import ClockMap

import numpy as np


def read_frame_times(path, expected_count=None):
    """Return timestamps and CSV rows after checking their encoded-frame indices."""
    path = Path(path)
    with path.open(newline="", encoding="utf-8-sig") as file:
        rows = list(csv.DictReader(file))
    try:
        indices = [int(row["frame_index"]) for row in rows]
        timestamps = np.asarray([float(row["lsl_timestamp"]) for row in rows])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"{path.name}: invalid frame index or timestamp") from exc
    if not rows or (expected_count is not None and len(rows) != expected_count):
        raise ValueError(f"{path.name}: frame CSV does not match the recorded frame count")
    if indices != list(range(len(rows))):
        raise ValueError(f"{path.name}: frame indices must be consecutive from zero")
    if not np.isfinite(timestamps).all() or np.any(np.diff(timestamps) <= 0):
        raise ValueError(f"{path.name}: frame timestamps must be finite and strictly increasing")
    return timestamps, rows


def anchor_clock_times(timestamps, anchors):
    """Read legacy whole-frame anchors or interpolated transition anchors."""
    times = np.asarray(timestamps, dtype=float)
    observed = []
    for anchor in anchors:
        index = anchor["frame_index"]
        if type(index) is not int or index < 0 or index >= len(times):
            raise ValueError("calibration frame index outside source video")
        stamp = times[index]
        if "fraction" in anchor:
            fraction = anchor["fraction"]
            if index == 0 or not isinstance(fraction, (int, float)) or not math.isfinite(fraction) or not 0 <= fraction <= 1:
                raise ValueError("Invalid interpolated calibration anchor")
            stamp = times[index-1]+fraction*(stamp-times[index-1])
        observed.append(stamp)
    return np.asarray(observed)


def apply_calibration_model(clock, anchors, observed, references, model):
    """Map clock timestamps using constant, piecewise, or burst-grouped piecewise offsets."""
    offsets = references - observed
    if model == "constant":
        return clock + float(np.median(offsets))
    if model == "piecewise":
        return clock + np.interp(clock, observed, offsets)
    if model == "piecewise_bursts":
        # Group ON/OFF edges belonging to the same flash burst so each burst
        # contributes one bias-canceled median offset at its mean time, then
        # interpolate smoothly across bursts over multi-hour recordings.
        burst_times, burst_offsets = [], []
        order = []
        grouped = {}
        for idx, anchor in enumerate(anchors):
            key = anchor.get("burst", f"_idx_{idx}")
            if key not in grouped:
                grouped[key] = []
                order.append(key)
            grouped[key].append(idx)
        for key in order:
            members = grouped[key]
            burst_times.append(float(np.mean(observed[members])))
            burst_offsets.append(float(np.median(offsets[members])))
        bt = np.asarray(burst_times, dtype=float)
        bo = np.asarray(burst_offsets, dtype=float)
        if len(bt) == 1:
            return clock + float(bo[0])
        if np.any(np.diff(bt) <= 0):
            raise ValueError("Calibration burst timestamps must be strictly increasing")
        return clock + np.interp(clock, bt, bo)
    raise ValueError(f"unknown calibration model {model}")


def resolve_video_clock(folder, filename, original, entry):
    """Return the monotonic observation clock array for a calibrated video entry."""
    clock_name = entry.get("clock", "lsl_arrival")
    if clock_name == "lsl_arrival":
        return original, clock_name
    if clock_name in ("source_unix_seconds", "neon_phone_clock"):
        csv_path = raw_file(folder, filename).with_suffix(".frames.csv")
        recorded, rows = read_frame_times(csv_path, len(original))
        source = np.asarray([float(r.get("source_unix_seconds") or "nan") for r in rows])
        if (len(source) != len(original) or not np.isfinite(source).all() or np.any(np.diff(source) <= 0)
                or not np.allclose(recorded, original, rtol=0, atol=1e-8)):
            raise ValueError(f"{filename}: missing or mismatched source-clock frame timestamps")
        if clock_name == "neon_phone_clock":
            clock_map = ClockMap.from_report(entry["phone_clock"])
            clock = clock_map(source)
            if not np.isfinite(clock).all() or np.any(np.diff(clock) <= 0):
                raise ValueError(f"{filename}: drift-corrected phone clock is not strictly increasing")
            return clock, clock_name
        return (source - float(entry["source_origin"])) + float(entry["lsl_origin"]), clock_name
    raise ValueError(f"{filename}: unknown calibration clock {clock_name}")


def corrected_timestamps(folder, filename, timestamps):
    original = np.asarray(timestamps, dtype=float)
    if original.ndim != 1 or not len(original) or not np.isfinite(original).all() or np.any(np.diff(original) <= 0):
        raise ValueError(f"{filename}: frame timestamps must be finite and strictly increasing")
    report = {"mode": "arrival_time_only", "video": filename}
    path = calibration_path(folder)
    if not path.exists():
        return original, report
    calibration = json.loads(path.read_text(encoding="utf-8"))
    entry = calibration.get("videos", {}).get(filename)
    if entry is None and filename == "Neon_Scene_Gaze.mp4":
        entry = calibration.get("videos", {}).get("Neon_Scene.mp4")
    if entry is None:
        return original, report
    model = entry.get("model", "piecewise")
    clock, clock_name = resolve_video_clock(folder, filename, original, entry)
    if model == "clock_only":
        report.update({
            "mode": "clock_synced_only",
            "model": model,
            "flash_source": entry.get("flash_source", "none"),
            "clock": clock_name,
            "min_offset_ms": float((clock - original).min() * 1000),
            "max_offset_ms": float((clock - original).max() * 1000),
            "validation": entry.get("validation", "Drift-tracked device clock without optical flash"),
            "reference": "Time-echo device clock sync (no optical flash applied)",
        })
        return clock, report
    anchors = entry.get("anchors", [])
    if len(anchors) < 2:
        raise ValueError(f"{filename}: calibration needs at least two measured flash matches")
    anchors = sorted(anchors, key=lambda a: a["frame_index"])
    indices = [a["frame_index"] for a in anchors]
    references = np.asarray([a["reference_lsl"] for a in anchors], dtype=float)
    if any(type(i) is not int or i < 0 or i >= len(original) for i in indices):
        raise ValueError(f"{filename}: calibration frame index outside source video")
    observed = anchor_clock_times(clock, anchors)
    if (not np.isfinite(clock).all() or not np.isfinite(observed).all()
            or not np.isfinite(references).all() or np.any(np.diff(observed) <= 0)
            or np.any(np.diff(references) <= 0)):
        raise ValueError(f"{filename}: flash matches must have increasing finite timestamps")
    # Piecewise offset changes accommodate measured latency changes. Outside the
    # observed interval, use the nearest measured offset rather than invent drift.
    try:
        corrected = apply_calibration_model(clock, anchors, observed, references, model)
    except ValueError as exc:
        raise ValueError(f"{filename}: {exc}") from exc
    flash_source = entry.get("flash_source", "screen_flash")
    reference_note = ("Raspberry Pi GPIO LED (microsecond hardware trigger; no display lag)"
                      if flash_source == "node_led"
                      else "Completed PC display draws, not measured photon emission or camera trigger")
    report.update({"mode": "measured_flash_correction", "flash_source": flash_source, "anchors": len(anchors),
        "first_anchor_lsl": float(references[0]), "last_anchor_lsl": float(references[-1]),
        "min_offset_ms": float((corrected-original).min()*1000), "max_offset_ms": float((corrected-original).max()*1000),
        "max_anchor_gap_seconds": float(np.diff(references).max()),
        "frames_outside_anchor_span": int(np.sum((clock < observed[0]) | (clock > observed[-1]))),
        "clock": clock_name, "interpolated_crossings": any("fraction" in a for a in anchors),
        "accuracy": "Not established by these anchors; verify against independent visible events",
        "reference": reference_note})
    report["model"] = model
    report["validation"] = entry.get("validation", "No independent validation matches supplied")
    return corrected, report


@locked_session
def add_anchor(folder, filename, frame_index, burst, phase):
    root = session_root(folder)
    manifest = json.loads(manifest_path(root).read_text(encoding="utf-8"))
    if not manifest.get("finished"):
        raise ValueError("Stop recording before adding calibration anchors")
    video = next((v for v in manifest.get("videos", []) if v["file"] == filename), None)
    if video is None:
        raise ValueError("Video is not an original recording listed in session.json")
    references = [s for s in manifest.get("sync_flashes", []) if s["burst"] == burst and s["phase"] == phase]
    if len(references) != 1 or not phase.startswith(("ON_", "OFF_")):
        raise ValueError("Choose a unique ON/OFF transition from the recorded sync flashes")
    timestamps, _ = read_frame_times(raw_file(root, video["frame_times"]), video.get("frames"))
    if type(frame_index) is not int or frame_index < 0 or frame_index >= len(timestamps):
        raise ValueError("Frame index outside the original video")
    reference = references[0]
    if not math.isfinite(reference["lsl_timestamp"]):
        raise ValueError("Invalid reference timestamp")
    path = calibration_path(root)
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"version": 1, "videos": {}}
    entry = data["videos"].setdefault(filename, {"anchors": []})
    if any(a["frame_index"] == frame_index or (a.get("burst"), a.get("phase")) == (burst, phase)
           for a in entry["anchors"]):
        raise ValueError("This frame or flash is already matched; edit sync_calibration.json to correct it")
    entry["anchors"].append({"frame_index": frame_index, "reference_lsl": reference["lsl_timestamp"],
                              "burst": burst, "phase": phase})
    entry["anchors"].sort(key=lambda anchor: anchor["frame_index"])
    observed = anchor_clock_times(timestamps, entry["anchors"])
    references = np.asarray([anchor["reference_lsl"] for anchor in entry["anchors"]], dtype=float)
    if not np.isfinite(references).all() or np.any(np.diff(references) <= 0) or np.any(np.diff(observed) <= 0):
        raise ValueError("Flash matches must have increasing finite timestamps")
    # A changed mapping has not passed the old held-out flash validation.
    entry["model"] = "piecewise"
    entry.pop("validation", None)
    data.pop("validation", None)
    data["method"] = "Measured flash anchors with manual edits; independent validation required"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
    temporary.replace(path)
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("session", type=Path)
    parser.add_argument("--video")
    parser.add_argument("--frame", type=int)
    parser.add_argument("--burst")
    parser.add_argument("--phase", choices=[f"{state}_{i}" for state in ("ON", "OFF") for i in (1,2,3)])
    args = parser.parse_args()
    if any(v is not None for v in (args.video, args.frame, args.burst, args.phase)):
        if any(v is None for v in (args.video, args.frame, args.burst, args.phase)):
            parser.error("Provide --video, --frame, --burst and --phase together")
        print(add_anchor(args.session, args.video, args.frame, args.burst, args.phase))
    else:
        manifest = json.loads(manifest_path(args.session).read_text(encoding="utf-8"))
        for video in manifest.get("videos", []):
            print(f"VIDEO {video['file']} ({video.get('frames', 0)} frames)")
        for reference in manifest.get("sync_flashes", []):
            print(f"FLASH {reference['burst']} {reference['phase']} LSL={reference['lsl_timestamp']:.9f}")


if __name__ == "__main__":
    main()
