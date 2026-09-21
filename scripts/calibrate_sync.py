"""Measure start-flash offsets from a screen ROI in each original video.

Run after recording: python scripts/calibrate_sync.py recordings/SESSION
Select the flashing screen area in each shown camera frame, then press Enter.
Two flashes estimate a fixed offset; the third checks it against a one-frame
target. This validates the start burst only, not transport stability later on.
"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

from session_layout import calibration_path, manifest_path, raw_file, session_root

import cv2
import numpy as np


def edge_fractions(brightness, indices):
    """Fraction from the preceding frame to the brightness threshold crossing."""
    brightness = np.asarray(brightness, dtype=float)
    low, high = np.percentile(brightness, [10, 99])
    return np.clip(((low+high)/2-brightness[indices-1]) /
                   (brightness[indices]-brightness[indices-1]), 0., 1.)


def detect_flash_matches(times, brightness, references, fps=30, max_delay=10, reference_off=None,
                         interpolate=False, observation_times=None):
    times, brightness, references = map(lambda x: np.asarray(x, dtype=float), (times, brightness, references))
    if len(references) != 3 or len(times) != len(brightness) or len(times) < 6:
        raise ValueError("Need three reference flashes and enough video frames")
    if not np.isfinite(fps) or fps <= 0 or not np.isfinite(max_delay) or max_delay <= 0:
        raise ValueError("FPS and maximum delay must be positive and finite")
    if not all(np.all(np.isfinite(x)) for x in (times, brightness, references)) or np.any(np.diff(times) <= 0):
        raise ValueError("Flash samples must be finite with increasing timestamps")
    clock = times if observation_times is None else np.asarray(observation_times, dtype=float)
    if clock.shape != times.shape or not np.isfinite(clock).all() or np.any(np.diff(clock) <= 0):
        raise ValueError("Observation clock must be finite and increasing with one timestamp per frame")
    if reference_off is not None:
        reference_off = np.asarray(reference_off, dtype=float)
        if reference_off.shape != (3,) or not np.all(np.isfinite(reference_off)) or np.any(reference_off <= references):
            raise ValueError("Need three valid flash OFF timestamps")
    low, high = np.percentile(brightness, [10, 99])
    if high-low < 20:
        raise ValueError("Screen brightness contrast too low; choose the screen area more tightly")
    on = brightness > (low+high)/2
    edges = np.flatnonzero(on[1:] & ~on[:-1]) + 1
    # Discard short spikes; a real flash stays bright for at least two frames.
    edges = np.array([i for i in edges if i+1 < len(on) and on[i+1]], dtype=int)
    candidates = []
    for a in range(len(edges)-2):
        chosen = edges[a:a+3]
        observed = clock[chosen]
        if interpolate:
            fractions = edge_fractions(brightness, chosen)
            observed = clock[chosen-1]+fractions*(clock[chosen]-clock[chosen-1])
        offsets = references-observed
        delay = times[chosen[0]]-references[0]
        if not -.2 <= delay <= max_delay:
            continue
        if np.max(np.abs(np.diff(observed)-np.diff(references))) > max(.12, 3/fps):
            continue
        if reference_off is not None:
            # Restoring the bright preview after the burst also makes a rising
            # edge. Require each pulse to finish and match its measured duration.
            falling = [np.flatnonzero(~on[i:]) for i in chosen]
            if any(len(end) == 0 for end in falling):
                continue
            ends = np.array([i + end[0] for i, end in zip(chosen, falling)])
            ends_at = clock[ends]
            if interpolate:
                fractions = edge_fractions(brightness, ends)
                ends_at = clock[ends-1]+fractions*(clock[ends]-clock[ends-1])
            widths = ends_at - observed
            if np.max(np.abs(widths - (reference_off-references))) > max(.12, 3/fps):
                continue
        correction = float(np.median(offsets[:2]))
        validation = float(observed[2]+correction-references[2])
        fit = float(np.max(np.abs(observed[:2]+correction-references[:2])))
        candidates.append((max(abs(validation), fit), chosen, correction, validation))
    if not candidates:
        raise ValueError("Could not identify the three-flash pattern in this screen ROI")
    candidates.sort(key=lambda c: c[0])
    error, indices, correction, validation = candidates[0]
    if error > 1/fps:
        raise ValueError(f"Flash alignment error {error*1000:.1f} ms exceeds one frame ({1000/fps:.1f} ms)")
    passing = [candidate for candidate in candidates if candidate[0] <= 1/fps]
    if len(passing) > 1:
        delays = ", ".join(f"{times[c[1][0]]-references[0]:.3f}s" for c in passing)
        raise ValueError(f"More than one matching flash pattern (delays: {delays}); select a tighter screen ROI or narrow --max-delay")
    return indices, correction, validation


def auto_screen_roi(capture, selected, times, references, reference_off, fps, max_delay,
                    interpolate=False, observation_times=None):
    """Find adjacent image patches that see the same complete flash sequence."""
    if reference_off is None:
        raise ValueError("Automatic detection requires all three ON/OFF reference pairs")
    capture.set(cv2.CAP_PROP_POS_FRAMES, int(selected[0]))
    traces = []
    shape = None
    # Fixed image grid makes detection independent of monitor orientation/size.
    for _ in selected:
        ok, frame = capture.read()
        if not ok:
            raise RuntimeError("Video ended before its timestamp CSV")
        shape = frame.shape
        gray = cv2.cvtColor(cv2.resize(frame, (384, 216)), cv2.COLOR_BGR2GRAY)
        traces.append(gray.reshape(9, 24, 16, 24).mean(axis=(1, 3)).ravel())
    traces = np.asarray(traces)
    candidates = []
    for cell in range(144):
        brightness = traces[:, cell]
        try:
            indices, offset, _ = detect_flash_matches(times[selected], brightness, references,
                fps=fps, max_delay=max_delay, reference_off=reference_off, interpolate=interpolate,
                observation_times=observation_times[selected] if observation_times is not None else None)
        except ValueError:
            continue
        contrast = float(np.diff(np.percentile(brightness, [10, 99]))[0])
        candidates.append({"cell": cell, "offset": offset, "contrast": contrast, "indices": indices})
    # Exposure changes in the room can produce weak, delayed inverse copies of
    # the screen pattern. Select high-contrast regions before comparing timing;
    # otherwise those background patches falsely veto a clear screen detection.
    # This threshold is image-based, independent of the cross-camera residual.
    if candidates:
        contrast_floor = .5 * max(c["contrast"] for c in candidates)
        candidates = [c for c in candidates if c["contrast"] >= contrast_floor]
    # A single changing pixel patch is insufficient; demand a neighboring patch
    # with independently matching pulse timing. Never choose between two bursts.
    supported = []
    for candidate in candidates:
        y, x = divmod(candidate["cell"], 16)
        neighbors = [other for other in candidates
                     if abs(other["cell"]//16-y)+abs(other["cell"]%16-x) == 1
                     and abs(other["offset"]-candidate["offset"]) <= 1/fps]
        if neighbors:
            supported.append(candidate)
    if not supported:
        raise ValueError("No unambiguous flashing screen found automatically; use manual screen selection")
    offsets = [c["offset"] for c in supported]
    if max(offsets)-min(offsets) > 2/fps:
        raise ValueError("Different image regions suggest competing flash times; use manual screen selection")
    best = max(supported, key=lambda c: c["contrast"])
    y, x = divmod(best["cell"], 16)
    left, top = round(x*shape[1]/16), round(y*shape[0]/9)
    right, bottom = round((x+1)*shape[1]/16), round((y+1)*shape[0]/9)
    return left, top, right-left, bottom-top


def calibrate_session(folder, max_delay=10, rois=None, automatic=False):
    root = session_root(folder)
    manifest = json.loads(manifest_path(root).read_text(encoding="utf-8"))
    if not manifest.get("finished"):
        raise ValueError("Stop recording before calibrating")
    references = [f for f in manifest.get("sync_flashes", []) if f["phase"].startswith("ON_")]
    if not references:
        raise ValueError("No sync flashes recorded. Record a new session and press SYNC FLASH while all cameras see the screen")
    videos = [v for v in manifest["videos"] if v.get("frames", 0) and v["name"] != "Neon_Scene_Gaze"]
    if not videos:
        raise ValueError("No original videos with recorded frames to calibrate")
    path = calibration_path(root)
    if path.exists():
        raise ValueError("sync_calibration.json already exists; preserve it before making a new calibration")
    output = {"version": 2, "method": "Interpolated brightness crossings; source clock when available", "videos": {}}
    for video in videos:
        relevant = [r for r in references if not video.get("recording_title") or r["recording_title"] == video["recording_title"]]
        if not relevant:
            raise ValueError(f"No reference flash during {video['file']}")
        burst = relevant[0]["burst"]
        if automatic:
            complete = []
            for candidate in dict.fromkeys(r["burst"] for r in relevant):
                events = [r for r in manifest.get("sync_flashes", []) if r["burst"] == candidate]
                if all(sum(r["phase"] == f"{phase}_{i}" for r in events) == 1
                       for phase in ("ON", "OFF") for i in (1, 2, 3)):
                    complete.append(candidate)
            if not complete:
                raise ValueError(f"{video['file']}: no complete three-flash burst during this recording")
            burst = complete[0]
        refs = sorted([r for r in relevant if r["burst"] == burst], key=lambda r: r["lsl_timestamp"])
        if len(refs) != 3:
            raise ValueError("Incomplete flash burst; use a complete burst")
        reference_times = [r["lsl_timestamp"] for r in refs]
        off_events = {r["phase"]: r["lsl_timestamp"] for r in manifest.get("sync_flashes", []) if r["burst"] == burst}
        reference_off = [off_events[f"OFF_{i}"] for i in range(1, 4)] if all(f"OFF_{i}" in off_events for i in range(1, 4)) else None
        with (raw_file(root, video["frame_times"])).open(newline="") as file:
            frame_rows = list(csv.DictReader(file))
        times = np.array([float(row["lsl_timestamp"]) for row in frame_rows])
        clock_times = times
        clock_info = {"clock": "lsl_arrival"}
        if video["name"] == "Neon_Scene":
            source = np.array([float(row.get("source_unix_seconds") or "nan") for row in frame_rows])
            if len(source) and np.isfinite(source).all() and np.all(np.diff(source) > 0):
                clock_times = (source-source[0])+times[0]
                clock_info = {"clock": "source_unix_seconds", "source_origin": float(source[0]),
                              "lsl_origin": float(times[0])}
        selected = np.flatnonzero((times >= reference_times[0]-1) & (times <= reference_times[-1]+max_delay+.5))
        if len(selected) < 6:
            raise ValueError(f"Insufficient recorded video around the flash: {video['file']}")
        capture = cv2.VideoCapture(str(raw_file(root, video["file"])))
        try:
            capture.set(cv2.CAP_PROP_POS_FRAMES, int(selected[0]))
            ok, image = capture.read()
            if not ok:
                raise RuntimeError(f"Cannot decode {video['file']}")
            print(f"Checking flashes: {video['file']}", flush=True)
            if automatic and rois is None:
                try:
                    x,y,w,h = auto_screen_roi(capture, selected, times, reference_times, reference_off,
                                             float(video.get("fps", 30)), max_delay,
                                             interpolate=True, observation_times=clock_times)
                except ValueError as exc:
                    raise ValueError(f"{video['file']}: {exc}") from exc
                print(f"  Automatically selected screen patch: {x}, {y}, {w}, {h}", flush=True)
            elif rois is not None:
                if video["file"] not in rois:
                    raise ValueError(f"Missing ROI for {video['file']}")
                x,y,w,h = map(int, rois[video["file"]])
            else:
                # A resized selection window fits laptops; map ROI to source pixels.
                scale = min(1, 1000/image.shape[1], 700/image.shape[0])
                preview = cv2.resize(image, None, fx=scale, fy=scale)
                window = "Select flashing screen: " + video["file"]
                rect = cv2.selectROI(window, preview, showCrosshair=True, fromCenter=False)
                cv2.destroyWindow(window)
                x,y,w,h = [round(value/scale) for value in rect]
            if w < 4 or h < 4 or x < 0 or y < 0 or x+w > image.shape[1] or y+h > image.shape[0]:
                raise ValueError(f"{video['file']}: calibration cancelled or invalid screen region")
            capture.set(cv2.CAP_PROP_POS_FRAMES, int(selected[0]))
            brightness = []
            for _ in selected:
                ok, image = capture.read()
                if not ok:
                    raise RuntimeError("Video ended before its timestamp CSV")
                brightness.append(float(cv2.cvtColor(image[y:y+h, x:x+w], cv2.COLOR_BGR2GRAY).mean()))
        finally:
            capture.release()
        diagnostics = root / "sync_diagnostics"
        diagnostics.mkdir(exist_ok=True)
        trace = diagnostics / (Path(video["file"]).stem + ".brightness.csv")
        with trace.open("w", newline="") as file:
            rows = csv.writer(file)
            rows.writerow(["frame_index", "lsl_timestamp", "mean_screen_brightness"])
            rows.writerows(zip(selected, times[selected], brightness))
        trace.with_suffix(".json").write_text(json.dumps({"video": video["file"], "roi": [x,y,w,h],
            "reference_on": reference_times, "reference_off": reference_off,
            "automatic_selection": automatic and rois is None, **clock_info,
            "interpolated_crossings": True}, indent=2), encoding="utf-8")
        try:
            local_indices, offset, validation = detect_flash_matches(times[selected], brightness, reference_times,
                fps=float(video.get("fps", 30)), max_delay=max_delay, reference_off=reference_off,
                interpolate=True, observation_times=clock_times[selected])
        except ValueError as exc:
            raise ValueError(f"{video['file']}: {exc}. Brightness trace saved to {trace}") from exc
        indices = selected[local_indices]
        fractions = edge_fractions(np.asarray(brightness), local_indices)
        print(f"{video['file']}: {clock_info['clock']}; third-flash error {validation*1000:+.1f} ms", flush=True)
        output["videos"][video["file"]] = {"model": "constant", **clock_info, "anchors": [
            {"frame_index": int(indices[i]), "fraction": float(fractions[i]), "reference_lsl": reference_times[i],
             "burst": burst, "phase": refs[i]["phase"]}
            for i in range(2)], "validation": {"frame_index": int(indices[2]), "reference_lsl": reference_times[2],
            "fraction": float(fractions[2]), "measurement": "Interpolated brightness threshold crossing",
            "residual_ms": validation*1000, "target_ms": 1000/float(video.get("fps",30)),
            "scope": "Start burst only; ongoing transport latency changes and drift are unmeasured"}}
    validations = [v["validation"] for v in output["videos"].values()]
    residuals = [v["residual_ms"] for v in validations]
    relative_error = max(residuals)-min(residuals)
    target = min(v["target_ms"] for v in validations)
    if relative_error > target:
        raise ValueError(f"Cross-camera third-flash spread {relative_error:.1f} ms exceeds one frame ({target:.1f} ms)")
    output["validation"] = {"third_flash_cross_camera_spread_ms": relative_error,
                            "target_ms": target, "scope": "Start burst only"}
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(output, indent=2), encoding="utf-8")
    temporary.replace(path)
    print(f"Saved measured calibration: {path}")
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("session", type=Path)
    parser.add_argument("--max-delay", type=float, default=10, help="maximum expected video delivery delay in seconds")
    parser.add_argument("--roi-config", type=Path, help='JSON mapping video filenames to [x, y, width, height] in original pixels')
    parser.add_argument("--auto", action="store_true", help="detect the flashing screen without interactive selection")
    args = parser.parse_args()
    if not np.isfinite(args.max_delay) or args.max_delay <= 0:
        parser.error("--max-delay must be positive and finite")
    try:
        rois = json.loads(args.roi_config.read_text(encoding="utf-8")) if args.roi_config else None
        calibrate_session(args.session, args.max_delay, rois=rois, automatic=args.auto)
    except (ValueError, RuntimeError, OSError, cv2.error) as exc:
        parser.exit(1, f"Calibration not applied: {exc}\nOriginal recordings and existing combined videos are unchanged.\n")
