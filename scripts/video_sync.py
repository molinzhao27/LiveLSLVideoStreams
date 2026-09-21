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

import numpy as np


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


def corrected_timestamps(folder, filename, timestamps):
    original = np.asarray(timestamps, dtype=float)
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
    anchors = entry.get("anchors", [])
    if len(anchors) < 2:
        raise ValueError(f"{filename}: calibration needs at least two measured flash matches")
    anchors = sorted(anchors, key=lambda a: a["frame_index"])
    indices = [a["frame_index"] for a in anchors]
    references = np.asarray([a["reference_lsl"] for a in anchors], dtype=float)
    if any(type(i) is not int or i < 0 or i >= len(original) for i in indices):
        raise ValueError(f"{filename}: calibration frame index outside source video")
    clock = original
    clock_name = entry.get("clock", "lsl_arrival")
    if clock_name == "source_unix_seconds":
        csv_path = raw_file(folder, filename).with_suffix(".frames.csv")
        with csv_path.open(newline="") as file:
            rows = list(csv.DictReader(file))
        source = np.asarray([float(r.get("source_unix_seconds") or "nan") for r in rows])
        recorded = np.asarray([float(r["lsl_timestamp"]) for r in rows])
        if (len(source) != len(original) or not np.isfinite(source).all() or np.any(np.diff(source) <= 0)
                or not np.allclose(recorded, original, rtol=0, atol=1e-8)):
            raise ValueError(f"{filename}: missing or mismatched source-clock frame timestamps")
        clock = (source-float(entry["source_origin"]))+float(entry["lsl_origin"])
    elif clock_name != "lsl_arrival":
        raise ValueError(f"{filename}: unknown calibration clock {clock_name}")
    observed = anchor_clock_times(clock, anchors)
    if (not np.isfinite(clock).all() or not np.isfinite(observed).all()
            or not np.isfinite(references).all() or np.any(np.diff(observed) <= 0)
            or np.any(np.diff(references) <= 0)):
        raise ValueError(f"{filename}: flash matches must have increasing finite timestamps")
    offsets = references-observed
    # Piecewise offset changes accommodate measured latency changes. Outside the
    # observed interval, use the nearest measured offset rather than invent drift.
    model = entry.get("model", "piecewise")
    if model == "constant":
        corrected = clock + float(np.median(offsets))
    elif model == "piecewise":
        corrected = clock + np.interp(clock, observed, offsets)
    else:
        raise ValueError(f"{filename}: unknown calibration model {model}")
    report.update({"mode": "measured_flash_correction", "anchors": len(anchors),
        "first_anchor_lsl": float(references[0]), "last_anchor_lsl": float(references[-1]),
        "min_offset_ms": float((corrected-original).min()*1000), "max_offset_ms": float((corrected-original).max()*1000),
        "max_anchor_gap_seconds": float(np.diff(references).max()),
        "frames_outside_anchor_span": int(np.sum((clock < observed[0]) | (clock > observed[-1]))),
        "clock": clock_name, "interpolated_crossings": any("fraction" in a for a in anchors),
        "accuracy": "Not established by these anchors; verify against independent visible events",
        "reference": "Completed PC display draws, not measured photon emission or camera trigger"})
    report["model"] = model
    report["validation"] = entry.get("validation", "No independent validation matches supplied")
    return corrected, report


def add_anchor(folder, filename, frame_index, burst, phase):
    import csv
    root = session_root(folder)
    manifest = json.loads(manifest_path(root).read_text(encoding="utf-8"))
    video = next((v for v in manifest.get("videos", []) if v["file"] == filename), None)
    if video is None:
        raise ValueError("Video is not an original recording listed in session.json")
    references = [s for s in manifest.get("sync_flashes", []) if s["burst"] == burst and s["phase"] == phase]
    if len(references) != 1 or not phase.startswith(("ON_", "OFF_")):
        raise ValueError("Choose a unique ON/OFF transition from the recorded sync flashes")
    with (raw_file(root, video["frame_times"])).open(newline="") as file:
        frame_count = sum(1 for _ in csv.DictReader(file))
    if frame_index < 0 or frame_index >= frame_count:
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
