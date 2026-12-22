"""Measure optical flash offsets (per-node GPIO LED or screen flash) in each video.

Run after recording: python scripts/calibrate_sync.py recordings/SESSION --auto
With per-node GPIO LED bursts or multiple screen-flash bursts, calibrates every
detected burst (piecewise_bursts); omit --auto to select a screen ROI manually.
Two pulses estimate a burst offset; the third checks it against a one-frame target.
"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

import cv2
import numpy as np
from session_layout import calibration_path, manifest_path, raw_file, session_root
from session_lock import locked_session
from video_sync import read_frame_times


def edge_fractions(brightness, indices):
    """Fraction from the preceding frame to the brightness threshold crossing."""
    brightness = np.asarray(brightness, dtype=float)
    low, high = np.percentile(brightness, [10, 99])
    return np.clip(((low+high)/2-brightness[indices-1]) /
                   (brightness[indices]-brightness[indices-1]), 0., 1.)


def detect_flash_details(times, brightness, references, fps=30, max_delay=10, reference_off=None,
                         interpolate=False, observation_times=None):
    """Detect a 3-flash sequence, returning rising/falling indices, offset, and validation.

    When both `reference_off` and `interpolate=True` are supplied, rising (ON)
    and falling (OFF) edges are combined so symmetric brightness-threshold,
    gamma, or auto-exposure shifts cancel out.
    """
    times, brightness, references = (np.asarray(x, dtype=float) for x in (times, brightness, references))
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
        on_fractions = None
        if interpolate:
            on_fractions = edge_fractions(brightness, chosen)
            observed = clock[chosen-1]+on_fractions*(clock[chosen]-clock[chosen-1])
        delay = times[chosen[0]]-references[0]
        if not -.2 <= delay <= max_delay:
            continue
        if np.max(np.abs(np.diff(observed)-np.diff(references))) > max(.12, 3/fps):
            continue
        ends = None
        off_fractions = None
        ends_at = None
        if reference_off is not None:
            # Restoring the bright preview after the burst also makes a rising
            # edge. Require each pulse to finish and match its measured duration.
            falling = [np.flatnonzero(~on[i:]) for i in chosen]
            if any(len(end) == 0 for end in falling):
                continue
            ends = np.array([i + end[0] for i, end in zip(chosen, falling)], dtype=int)
            ends_at = clock[ends]
            if interpolate:
                off_fractions = edge_fractions(brightness, ends)
                ends_at = clock[ends-1]+off_fractions*(clock[ends]-clock[ends-1])
            widths = ends_at - observed
            if np.max(np.abs(widths - (reference_off-references))) > max(.12, 3/fps):
                continue
        if interpolate and reference_off is not None and ends_at is not None:
            # Combining ON and OFF edges cancels symmetric threshold/gamma bias.
            pulse_offsets = 0.5 * ((references - observed) + (reference_off - ends_at))
            edge_offsets = np.concatenate([references[:2] - observed[:2], reference_off[:2] - ends_at[:2]])
            correction = float(np.median(edge_offsets))
            validation = float(0.5 * ((observed[2] - references[2]) + (ends_at[2] - reference_off[2])) + correction)
            fit = float(np.max(np.abs(correction - pulse_offsets[:2])))
        else:
            offsets = references-observed
            correction = float(np.median(offsets[:2]))
            validation = float(observed[2]+correction-references[2])
            fit = float(np.max(np.abs(observed[:2]+correction-references[:2])))
        candidates.append((max(abs(validation), fit), chosen, ends, correction, validation, on_fractions, off_fractions))
    if not candidates:
        raise ValueError("Could not identify the three-flash pattern in this screen ROI")
    candidates.sort(key=lambda c: c[0])
    error, indices, end_indices, correction, validation, on_frac, off_frac = candidates[0]
    if error > 1/fps:
        raise ValueError(f"Flash alignment error {error*1000:.1f} ms exceeds one frame ({1000/fps:.1f} ms)")
    passing = [candidate for candidate in candidates if candidate[0] <= 1/fps]
    if len(passing) > 1:
        delays = ", ".join(f"{times[c[1][0]]-references[0]:.3f}s" for c in passing)
        raise ValueError(f"More than one matching flash pattern (delays: {delays}); select a tighter screen ROI or narrow --max-delay")
    return {
        "indices": indices,
        "end_indices": end_indices,
        "correction": correction,
        "validation": validation,
        "on_fractions": on_frac,
        "off_fractions": off_frac,
    }


def detect_flash_matches(times, brightness, references, fps=30, max_delay=10, reference_off=None,
                         interpolate=False, observation_times=None):
    result = detect_flash_details(times, brightness, references, fps=fps, max_delay=max_delay,
                                  reference_off=reference_off, interpolate=interpolate,
                                  observation_times=observation_times)
    return result["indices"], result["correction"], result["validation"]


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


def auto_led_roi(capture, selected, times, references, reference_off, fps, max_delay,
                 interpolate=False, observation_times=None):
    """Locate a small corner LED or optical fiber without requiring multi-cell area.

    Uses a 32x18 grid over max-RGB intensity (95th percentile per cell) so even
    a ~10 px red/green/white LED dot pops cleanly against room backgrounds, then
    tightens the ROI to the actual pulsing pixels inside the winning cell.
    """
    if reference_off is None:
        raise ValueError("Automatic LED detection requires all three ON/OFF reference pairs")
    capture.set(cv2.CAP_PROP_POS_FRAMES, int(selected[0]))
    traces = []
    small_frames = []
    shape = None
    grid_h, grid_w = 18, 32
    cell_h, cell_w = 12, 12  # 384 x 216
    for _ in selected:
        ok, frame = capture.read()
        if not ok:
            raise RuntimeError("Video ended before its timestamp CSV")
        shape = frame.shape
        resized = cv2.resize(frame, (grid_w * cell_w, grid_h * cell_h), interpolation=cv2.INTER_AREA)
        # Max RGB channel keeps pure red/green/blue LEDs at full brightness.
        bright = resized.max(axis=2)
        small_frames.append(bright)
        cells = bright.reshape(grid_h, cell_h, grid_w, cell_w).transpose(0, 2, 1, 3).reshape(grid_h * grid_w, -1)
        traces.append(np.percentile(cells, 95, axis=1))
    traces = np.asarray(traces)
    candidates = []
    obs_sel = observation_times[selected] if observation_times is not None else None
    for cell in range(grid_h * grid_w):
        brightness = traces[:, cell]
        contrast = float(np.diff(np.percentile(brightness, [10, 99]))[0])
        if contrast < 35:
            continue
        try:
            indices, offset, _ = detect_flash_matches(
                times[selected], brightness, references, fps=fps, max_delay=max_delay,
                reference_off=reference_off, interpolate=interpolate, observation_times=obs_sel,
            )
        except ValueError:
            continue
        candidates.append({"cell": cell, "offset": offset, "contrast": contrast, "indices": indices})
    if not candidates:
        raise ValueError("No unambiguous pulsing LED found automatically; pass --led-roi or select manually")
    contrast_floor = 0.5 * max(c["contrast"] for c in candidates)
    strong = [c for c in candidates if c["contrast"] >= contrast_floor]
    offsets = [c["offset"] for c in strong]
    if max(offsets) - min(offsets) > 2 / fps:
        raise ValueError("Different image regions suggest competing LED flash times; set an explicit --led-roi")
    best = max(strong, key=lambda c: c["contrast"])
    y, x = divmod(best["cell"], grid_w)
    # Refine inside the winning cell (with 1-cell margin) using ON-minus-OFF diff.
    y0, y1 = max(0, y * cell_h - 4), min(grid_h * cell_h, (y + 1) * cell_h + 4)
    x0, x1 = max(0, x * cell_w - 4), min(grid_w * cell_w, (x + 1) * cell_w + 4)
    stack = np.asarray([f[y0:y1, x0:x1] for f in small_frames], dtype=float)
    on_idx = best["indices"]
    on_mask = np.zeros(len(selected), dtype=bool)
    for idx in on_idx:
        on_mask[idx:min(len(selected), idx + 3)] = True
    off_mask = ~on_mask
    if on_mask.any() and off_mask.any():
        diff = stack[on_mask].mean(axis=0) - stack[off_mask].mean(axis=0)
        peak = float(diff.max())
        if peak >= 25:
            ys, xs = np.nonzero(diff >= 0.4 * peak)
            if len(xs) >= 1:
                rx0, rx1 = x0 + int(xs.min()), x0 + int(xs.max()) + 1
                ry0, ry1 = y0 + int(ys.min()), y0 + int(ys.max()) + 1
                left = max(0, int(np.floor(rx0 * shape[1] / (grid_w * cell_w))) - 2)
                top = max(0, int(np.floor(ry0 * shape[0] / (grid_h * cell_h))) - 2)
                right = min(shape[1], int(np.ceil(rx1 * shape[1] / (grid_w * cell_w))) + 2)
                bottom = min(shape[0], int(np.ceil(ry1 * shape[0] / (grid_h * cell_h))) + 2)
                if right - left >= 4 and bottom - top >= 4:
                    return left, top, right - left, bottom - top
    left, top = round(x * shape[1] / grid_w), round(y * shape[0] / grid_h)
    right, bottom = round((x + 1) * shape[1] / grid_w), round((y + 1) * shape[0] / grid_h)
    return left, top, max(4, right - left), max(4, bottom - top)


def _load_neon_phone_clock(root):
    """Build a drift-corrected Neon PhoneClock from recorded Neon_ClockOffset checks if present."""
    xdf_path = raw_file(root, "streams.xdf")
    if not xdf_path.exists():
        return None
    try:
        import pyxdf
        from neon_sync import phone_clock
        streams, _ = pyxdf.load_xdf(str(xdf_path), synchronize_clocks=False, dejitter_timestamps=False)
        checks = next((s for s in streams if s["info"]["name"][0] == "Neon_ClockOffset"), None)
        if checks is None or len(checks.get("time_stamps", [])) < 2:
            return None
        return phone_clock([checks])
    except Exception:
        return None


def _burst_references(all_events, relevant, burst):
    refs = sorted([r for r in relevant if r["burst"] == burst], key=lambda r: r["lsl_timestamp"])
    if len(refs) != 3:
        raise ValueError("Incomplete flash burst; use a complete burst")
    reference_times = [r["lsl_timestamp"] for r in refs]
    off_events = {r["phase"]: r["lsl_timestamp"] for r in all_events if r["burst"] == burst}
    reference_off = [off_events[f"OFF_{i}"] for i in range(1, 4)] if all(f"OFF_{i}" in off_events for i in range(1, 4)) else None
    return refs, reference_times, reference_off


def _complete_bursts(all_events, relevant):
    complete = []
    for candidate in dict.fromkeys(r["burst"] for r in relevant):
        events = [r for r in all_events if r["burst"] == candidate]
        if all(sum(r["phase"] == f"{phase}_{i}" for r in events) == 1
               for phase in ("ON", "OFF") for i in (1, 2, 3)):
            complete.append(candidate)
    return complete


def _roi_brightness(image, x, y, w, h, flash_source):
    patch = image[y:y+h, x:x+w]
    if flash_source == "node_led":
        return float(patch.max(axis=2).mean())
    return float(cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY).mean())


@locked_session
def calibrate_session(folder, max_delay=10, rois=None, automatic=False):
    root = session_root(folder)
    manifest = json.loads(manifest_path(root).read_text(encoding="utf-8"))
    if not manifest.get("finished"):
        raise ValueError("Stop recording before calibrating")
    videos = [v for v in manifest["videos"] if v.get("frames", 0) and v["name"] != "Neon_Scene_Gaze"]
    if not videos:
        raise ValueError("No original videos with recorded frames to calibrate")
    screen_events = manifest.get("sync_flashes", [])
    screen_references = [f for f in screen_events if f["phase"].startswith("ON_")]
    has_node_leds = any(any(f["phase"].startswith("ON_") for f in v.get("led_flashes", [])) for v in videos)
    if not screen_references and not has_node_leds:
        raise ValueError("No sync flashes or per-node GPIO LED bursts recorded")
    neon_ref_video = next((v for v in videos if v.get("neon_reference") and v.get("led_flashes")), None)
    path = calibration_path(root)
    if path.exists():
        raise ValueError("sync_calibration.json already exists; preserve it before making a new calibration")
    neon_clock = _load_neon_phone_clock(root)
    method = ("Per-node GPIO LED sync (microsecond hardware trigger; no display lag)"
              if has_node_leds and not screen_references
              else "Interpolated ON/OFF brightness crossings; drift-tracked source clock when available")
    output = {"version": 4, "method": method, "videos": {}}
    burst_residuals = {}  # burst_id -> list of (residual_ms, target_ms)
    optical_validations = []
    for video in videos:
        times, frame_rows = read_frame_times(raw_file(root, video["frame_times"]), video.get("frames"))
        clock_times = times
        clock_info = {"clock": "lsl_arrival"}
        if video["name"] == "Neon_Scene":
            source = np.array([float(row.get("source_unix_seconds") or "nan") for row in frame_rows])
            if len(source) and np.isfinite(source).all() and np.all(np.diff(source) > 0):
                if neon_clock is not None:
                    mapped = neon_clock(source)
                    if np.isfinite(mapped).all() and np.all(np.diff(mapped) > 0):
                        clock_times = mapped
                        clock_info = {"clock": "neon_phone_clock", "phone_clock": neon_clock.report()}
                if clock_info["clock"] == "lsl_arrival":
                    clock_times = (source-source[0])+times[0]
                    clock_info = {"clock": "source_unix_seconds", "source_origin": float(source[0]),
                                  "lsl_origin": float(times[0])}

        # Choose optical reference source for this video:
        # 1) Own per-node GPIO LED bursts (primary wireless-node design)
        # 2) Shared screen flashes (legacy/USB fallback)
        # 3) Designated node LED for Neon if configured, else Neon time-echo clock-only sync.
        video_led_events = video.get("led_flashes", [])
        video_led_refs = [f for f in video_led_events if f["phase"].startswith("ON_")]
        fixed_roi = video.get("led_roi")
        if video_led_refs:
            flash_source = "node_led"
            all_events = video_led_events
            relevant = video_led_refs
        elif screen_references:
            flash_source = "screen_flash"
            all_events = screen_events
            relevant = [r for r in screen_references
                        if not video.get("recording_title") or r["recording_title"] == video["recording_title"]]
        elif (video["name"] == "Neon_Scene" or video["name"].startswith("Neon_Companion_Scene")):
            if neon_ref_video is not None:
                flash_source = "node_led"
                all_events = neon_ref_video.get("led_flashes", [])
                relevant = [f for f in all_events if f["phase"].startswith("ON_")]
                fixed_roi = None
            elif video["name"].startswith("Neon_Companion_Scene") or clock_info["clock"] == "neon_phone_clock":
                output["videos"][video["file"]] = {
                    "model": "clock_only",
                    "flash_source": "none",
                    **clock_info,
                    "anchors": [],
                    "validation": {
                        "mode": "clock_synced_only",
                        "scope": "Drift-tracked Neon phone clock (no optical flash reference for Neon)",
                    },
                }
                print(f"{video['file']}: clock_only ({clock_info['clock']}); no optical flash required", flush=True)
                continue
            else:
                raise ValueError(f"No reference flash or Neon_ClockOffset available for {video['file']}")
        else:
            raise ValueError(f"No reference flash or per-node LED burst during {video['file']}")

        if not relevant:
            raise ValueError(f"No reference flash during {video['file']}")
        if automatic:
            complete = _complete_bursts(all_events, relevant)
            if not complete:
                raise ValueError(f"{video['file']}: no complete three-flash burst during this recording")
            bursts_to_try = complete
        else:
            bursts_to_try = [relevant[0]["burst"]]

        fps = float(video.get("fps", 30))
        target_ms = 1000 / fps
        diagnostics = root / "sync_diagnostics"
        diagnostics.mkdir(exist_ok=True)
        calibrated_bursts = []
        skipped_bursts = []
        first_error = None
        capture = cv2.VideoCapture(str(raw_file(root, video["file"])))
        try:
            burst_infos = [(b, *_burst_references(all_events, relevant, b)) for b in bursts_to_try]
            burst_infos.sort(key=lambda item: item[2][0])
            for burst_idx, (burst, refs, reference_times, reference_off) in enumerate(burst_infos):
                window_end = reference_times[-1] + max_delay + .5
                effective_max_delay = max_delay
                if burst_idx + 1 < len(burst_infos):
                    next_start = burst_infos[burst_idx + 1][2][0]
                    # Prevent an adjacent later burst from falling inside this burst's search window.
                    if next_start > reference_times[-1] + .5:
                        window_end = min(window_end, next_start - .25)
                        effective_max_delay = max(.5, min(max_delay, window_end - reference_times[-1]))
                selected = np.flatnonzero((times >= reference_times[0]-1) & (times <= window_end))
                if len(selected) < 6:
                    err = ValueError(f"Insufficient recorded video around the flash: {video['file']}")
                    if not calibrated_bursts and len(burst_infos) == 1:
                        raise err
                    first_error = first_error or err
                    skipped_bursts.append({"burst": burst, "reason": str(err)})
                    continue
                capture.set(cv2.CAP_PROP_POS_FRAMES, int(selected[0]))
                ok, image = capture.read()
                if not ok:
                    raise RuntimeError(f"Cannot decode {video['file']}")
                label = "LED burst" if flash_source == "node_led" else "flashes"
                print(f"Checking {label} ({burst}): {video['file']}", flush=True)
                try:
                    if rois is not None:
                        if video["file"] not in rois:
                            raise ValueError(f"Missing ROI for {video['file']}")
                        x, y, w, h = map(int, rois[video["file"]])
                    elif flash_source == "node_led" and fixed_roi is not None:
                        x, y, w, h = map(int, fixed_roi)
                    elif automatic:
                        finder = auto_led_roi if flash_source == "node_led" else auto_screen_roi
                        x, y, w, h = finder(capture, selected, times, reference_times, reference_off,
                                            fps, effective_max_delay, interpolate=True, observation_times=clock_times)
                        kind_name = "LED patch" if flash_source == "node_led" else "screen patch"
                        print(f"  Automatically selected {kind_name}: {x}, {y}, {w}, {h}", flush=True)
                    else:
                        # A resized selection window fits laptops; map ROI to source pixels.
                        scale = min(1, 1000/image.shape[1], 700/image.shape[0])
                        preview = cv2.resize(image, None, fx=scale, fy=scale)
                        prompt = "Select LED: " if flash_source == "node_led" else "Select flashing screen: "
                        window = prompt + video["file"]
                        rect = cv2.selectROI(window, preview, showCrosshair=True, fromCenter=False)
                        cv2.destroyWindow(window)
                        x, y, w, h = [round(value/scale) for value in rect]
                    if w < 4 or h < 4 or x < 0 or y < 0 or x+w > image.shape[1] or y+h > image.shape[0]:
                        raise ValueError(f"{video['file']}: calibration cancelled or invalid region")
                    capture.set(cv2.CAP_PROP_POS_FRAMES, int(selected[0]))
                    brightness = []
                    for _ in selected:
                        ok, image = capture.read()
                        if not ok:
                            raise RuntimeError("Video ended before its timestamp CSV")
                        brightness.append(_roi_brightness(image, x, y, w, h, flash_source))
                except ValueError as exc:
                    err = ValueError(f"{video['file']}: {exc}")
                    if len(burst_infos) == 1:
                        raise err from exc
                    first_error = first_error or err
                    skipped_bursts.append({"burst": burst, "reason": str(exc)})
                    continue
                suffix = "" if burst_idx == 0 else f"_{burst}"
                trace = diagnostics / (Path(video["file"]).stem + suffix + ".brightness.csv")
                with trace.open("w", newline="") as file:
                    rows = csv.writer(file)
                    rows.writerow(["frame_index", "lsl_timestamp", "mean_screen_brightness"])
                    rows.writerows(zip(selected, times[selected], brightness))
                trace.with_suffix(".json").write_text(json.dumps({"video": video["file"], "burst": burst,
                    "flash_source": flash_source, "roi": [x, y, w, h],
                    "reference_on": reference_times, "reference_off": reference_off,
                    "automatic_selection": automatic and rois is None and fixed_roi is None, **clock_info,
                    "interpolated_crossings": True}, indent=2), encoding="utf-8")
                try:
                    details = detect_flash_details(times[selected], brightness, reference_times,
                        fps=fps, max_delay=effective_max_delay, reference_off=reference_off,
                        interpolate=True, observation_times=clock_times[selected])
                except ValueError as exc:
                    err = ValueError(f"{video['file']}: {exc}. Brightness trace saved to {trace}")
                    if len(burst_infos) == 1:
                        raise err from exc
                    first_error = first_error or err
                    skipped_bursts.append({"burst": burst, "reason": str(exc)})
                    continue
                indices = selected[details["indices"]]
                on_fracs = details["on_fractions"]
                end_indices = selected[details["end_indices"]] if details["end_indices"] is not None else None
                off_fracs = details["off_fractions"]
                validation = details["validation"]
                print(f"{video['file']} [{burst}]: {clock_info['clock']} ({flash_source}); third-flash error {validation*1000:+.1f} ms", flush=True)
                burst_anchors = []
                for i in range(2):
                    burst_anchors.append({
                        "frame_index": int(indices[i]), "fraction": float(on_fracs[i]),
                        "reference_lsl": reference_times[i], "burst": burst, "phase": refs[i]["phase"],
                    })
                    if end_indices is not None and reference_off is not None and off_fracs is not None:
                        burst_anchors.append({
                            "frame_index": int(end_indices[i]), "fraction": float(off_fracs[i]),
                            "reference_lsl": reference_off[i], "burst": burst, "phase": f"OFF_{i+1}",
                        })
                val_entry = {
                    "burst": burst, "frame_index": int(indices[2]), "reference_lsl": reference_times[2],
                    "fraction": float(on_fracs[2]),
                    "measurement": ("Interpolated ON/OFF brightness threshold crossings"
                                    if end_indices is not None else "Interpolated brightness threshold crossing"),
                    "residual_ms": validation * 1000, "target_ms": target_ms,
                    "offset_ms": details["correction"] * 1000,
                }
                if end_indices is not None and reference_off is not None and off_fracs is not None:
                    val_entry["off_frame_index"] = int(end_indices[2])
                    val_entry["off_fraction"] = float(off_fracs[2])
                    val_entry["off_reference_lsl"] = reference_off[2]
                calibrated_bursts.append({"burst": burst, "anchors": burst_anchors, "validation": val_entry,
                                          "offset_ms": details["correction"] * 1000})
                burst_residuals.setdefault(burst, []).append((validation * 1000, target_ms))
        finally:
            capture.release()

        if not calibrated_bursts:
            raise first_error or ValueError(f"{video['file']}: no flash burst could be calibrated")
        all_anchors = [a for b in calibrated_bursts for a in b["anchors"]]
        model = "piecewise_bursts" if len(calibrated_bursts) >= 2 else "constant"
        offsets_ms = [b["offset_ms"] for b in calibrated_bursts]
        scope = (f"Multi-burst calibration ({len(calibrated_bursts)} bursts); "
                 f"max offset change {max(offsets_ms)-min(offsets_ms):.2f} ms"
                 if len(calibrated_bursts) >= 2
                 else "Start burst only; ongoing transport latency changes and drift are unmeasured")
        primary_val = dict(calibrated_bursts[0]["validation"], scope=scope)
        entry = {"model": model, "flash_source": flash_source, **clock_info, "anchors": all_anchors,
                 "bursts_calibrated": len(calibrated_bursts), "validation": primary_val}
        if len(calibrated_bursts) >= 2:
            entry["burst_validations"] = [b["validation"] for b in calibrated_bursts]
            entry["max_burst_offset_change_ms"] = round(max(offsets_ms) - min(offsets_ms), 3)
        if skipped_bursts:
            entry["skipped_bursts"] = skipped_bursts
        output["videos"][video["file"]] = entry
        optical_validations.append(primary_val)

    per_burst_spread = {}
    for burst, entries in burst_residuals.items():
        res = [r for r, _ in entries]
        target = min(t for _, t in entries)
        spread = max(res) - min(res)
        if spread > target:
            raise ValueError(f"Cross-camera third-flash spread on burst {burst} ({spread:.1f} ms) exceeds one frame ({target:.1f} ms)")
        per_burst_spread[burst] = {"third_flash_cross_camera_spread_ms": spread, "target_ms": target, "cameras": len(entries)}
    if not optical_validations:
        raise ValueError("No video could be optically calibrated")
    residuals = [v["residual_ms"] for v in optical_validations]
    relative_error = max(residuals) - min(residuals)
    target = min(v["target_ms"] for v in optical_validations)
    if relative_error > target:
        raise ValueError(f"Cross-camera third-flash spread {relative_error:.1f} ms exceeds one frame ({target:.1f} ms)")
    multi = any(v.get("bursts_calibrated", 1) >= 2 for v in output["videos"].values())
    output["validation"] = {
        "third_flash_cross_camera_spread_ms": relative_error,
        "target_ms": target,
        "scope": "Multiple calibrated bursts across session" if multi else "Start burst only",
        "per_burst": per_burst_spread,
    }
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
