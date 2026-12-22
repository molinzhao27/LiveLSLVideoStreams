"""Render a timestamp-aligned camera mosaic from a record_session.py folder.

    python scripts/combine_videos.py recordings/<session-folder>
"""
from __future__ import annotations

import argparse
import csv
import itertools
import json
import math
import tempfile
from contextlib import ExitStack
from pathlib import Path

import cv2
import numpy as np
from session_layout import manifest_path, raw_file, session_root
from session_lock import locked_session
from video_sync import corrected_timestamps, read_frame_times


def grid_shape(count):
    if count < 1:
        raise ValueError("Need at least one video")
    columns = math.ceil(math.sqrt(count))
    return math.ceil(count / columns), columns


class TimedClip:
    def __init__(self, root, video, boundaries):
        self.path = raw_file(root, video["file"])
        self.video = video
        self.stamps, _ = read_frame_times(raw_file(root, video["frame_times"]), video.get("frames"))
        fps = float(video.get("fps", 30))
        if not math.isfinite(fps) or fps <= 0:
            raise ValueError(f"Invalid source frame rate: {video['file']}")
        boundary = boundaries.get(video.get("recording_title"), {})
        self.start = boundary.get("start_lsl", self.stamps[0])
        self.end = boundary.get("stop_lsl") or self.stamps[-1] + 1/fps
        if self.start > self.stamps[0] or self.end <= self.stamps[-1]:
            raise ValueError(f"Clip boundaries do not contain frames: {video['file']}")
        self.stamps, self.calibration = corrected_timestamps(root, video["file"], self.stamps)
        if self.calibration["mode"] != "arrival_time_only":
            self.start, self.end = float(self.stamps[0]), float(self.stamps[-1]) + 1/fps
        self.capture = None
        self.index = -1
        self.frame = None

    def at(self, stamp):
        if stamp < self.stamps[0] or stamp >= self.end:
            return None, -1
        if self.capture is None:
            self.capture = cv2.VideoCapture(str(self.path))
            if not self.capture.isOpened():
                raise RuntimeError(f"Cannot open {self.path.name}")
        while self.index + 1 < len(self.stamps) and self.stamps[self.index + 1] <= stamp:
            ok, self.frame = self.capture.read()
            if not ok:
                raise RuntimeError(f"Cannot decode frame {self.index+1} in {self.path.name}")
            self.index += 1
        return self.frame, self.index

    def close(self):
        if self.capture is not None:
            self.capture.release()
            self.capture = None


def video_groups(root, manifest):
    """One tile per camera across repeated clips; prefer annotated Neon once."""
    videos = [v for v in manifest.get("videos", []) if v.get("frames", 0) > 0]
    overlay = any(v["name"] == "Neon_Scene_Gaze" for v in videos)
    boundaries = {c["title"]: c for c in manifest.get("gopro_recordings", [])}
    groups = {}
    for video in videos:
        name = video["name"]
        if overlay and name == "Neon_Scene":
            continue
        slot = video.get("camera_slot") or ("Neon scene + gaze" if name == "Neon_Scene_Gaze" else name)
        groups.setdefault(slot, []).append(TimedClip(root, video, boundaries))
    for clips in groups.values():
        clips.sort(key=lambda c: c.start)
        if any(a.end > b.start for a, b in itertools.pairwise(clips)):
            raise ValueError(f"Overlapping recordings for {clips[0].video.get('camera_slot')}")
    return dict(sorted(groups.items(), key=lambda item: (
        not item[0].startswith("GoPro_"),
        int(item[0].split("_")[1]) if item[0].startswith("GoPro_") and item[0].split("_")[1].isdigit() else 0,
        item[0])))


def draw_tile(canvas, rectangle, label, frame, age=0):
    x, y, width, height = rectangle
    header = min(30, max(14, height // 8))
    tile = canvas[y:y+height, x:x+width]
    tile[:] = (0, 0, 0)
    if frame is not None:
        scale = min(width / frame.shape[1], (height-header) / frame.shape[0])
        w, h = max(1, round(frame.shape[1]*scale)), max(1, round(frame.shape[0]*scale))
        resized = cv2.resize(frame, (w, h), interpolation=cv2.INTER_AREA)
        left, top = (width-w)//2, header+(height-header-h)//2
        tile[top:top+h, left:left+w] = resized
    suffix = " | no recording" if frame is None else f" | held {age:.1f}s" if age > 1 else ""
    text = label + suffix
    font_scale = min(.65, max(.25, width / 700))
    cv2.putText(tile, text, (6, header-6), cv2.FONT_HERSHEY_SIMPLEX, font_scale, (255,255,255), 1, cv2.LINE_AA)


@locked_session
def combine_session(folder, fps=30, width=1920, height=1080, require_calibration=False,
                    include_lsl=True, lsl_window=4.):
    """One full-session mosaic with a CSV tracing every tile to its source frame."""
    if not math.isfinite(fps) or fps <= 0 or min(width, height) < 128 or width % 2 or height % 2:
        raise ValueError("Use positive finite fps and even dimensions of at least 128 pixels")
    if not math.isfinite(lsl_window) or lsl_window <= 0:
        raise ValueError("LSL history window must be positive and finite")
    root = session_root(folder).resolve()
    manifest_file = manifest_path(root)
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    if not manifest.get("finished"):
        raise ValueError("Stop the session before combining videos")
    groups = video_groups(root, manifest)
    if not groups:
        return None
    panel = None
    if include_lsl:
        from lsl_video_panel import LslPanel
        try:
            panel = LslPanel.load(root, manifest, window=lsl_window)
        except Exception as exc:
            print(f"LSL data panel could not load: {exc}", flush=True)
            panel = LslPanel({}, lsl_window, [str(exc)])
    feeds = list(groups) + ([panel.label] if panel else [])
    rows, columns = grid_shape(len(feeds))
    if width // columns < 32 or height // rows < 32:
        raise ValueError("Output dimensions are too small for this many videos")
    all_clips = [clip for clips in groups.values() for clip in clips]
    missing_calibration = [c.path.name for c in all_clips if c.calibration["mode"] == "arrival_time_only"]
    if require_calibration and missing_calibration:
        raise ValueError("Missing measured calibration: " + ", ".join(missing_calibration))
    start, end = min(c.start for c in all_clips), max(c.end for c in all_clips)
    frame_count = math.ceil((end-start)*fps)
    output = root / "combined.mp4"
    suffix = 1
    while output.exists() or output.with_suffix(".frames.csv").exists():
        suffix += 1
        output = root / f"combined_{suffix}.mp4"
    sidecar = output.with_suffix(".frames.csv")
    with tempfile.TemporaryDirectory(dir=root, prefix=".combined_") as temp_dir:
        temporary_video = Path(temp_dir) / output.name
        temporary_csv = Path(temp_dir) / sidecar.name
        writer = None
        progress_step = max(1, frame_count // 10)
        try:
            writer = cv2.VideoWriter(str(temporary_video), cv2.VideoWriter_fourcc(*"mp4v"), fps, (width, height))
            if not writer.isOpened():
                raise RuntimeError(f"Cannot write {output}")
            with temporary_csv.open("w", newline="", encoding="utf-8") as file:
                log = csv.writer(file)
                log.writerow(["frame_index", "lsl_timestamp", *[column for label in groups
                    for column in (label+"_file", label+"_frame_index", label+"_source_lsl_timestamp")],
                    *(panel.columns() if panel else [])])
                for i in range(frame_count):
                    stamp = start + i/fps
                    canvas = np.zeros((height, width, 3), dtype=np.uint8)
                    mapping = [i, f"{stamp:.9f}"]
                    for tile_index, (label, clips) in enumerate(groups.items()):
                        active = None
                        for clip in clips:
                            if clip.end <= stamp:
                                clip.close()
                            elif clip.start <= stamp:
                                active = clip
                                break
                        frame, source_index = active.at(stamp) if active else (None, -1)
                        row, col = divmod(tile_index, columns)
                        x, y = col*width//columns, row*height//rows
                        tile_w, tile_h = (col+1)*width//columns-x, (row+1)*height//rows-y
                        age = stamp-active.stamps[source_index] if source_index >= 0 else 0
                        mode = active.calibration["mode"] if active is not None else "arrival_time_only"
                        if mode == "arrival_time_only":
                            timing_label = " [arrival time]"
                        elif mode == "clock_synced_only":
                            timing_label = " [clock-synced]"
                        elif active.calibration.get("flash_source") == "node_led":
                            timing_label = " [LED-synced]"
                        else:
                            timing_label = " [flash-corrected]"
                        draw_tile(canvas, (x, y, tile_w, tile_h), label + timing_label, frame, age)
                        mapping.extend([active.path.name if source_index >= 0 else "", source_index,
                                        active.stamps[source_index] if source_index >= 0 else ""])
                    if panel:
                        row, col = divmod(len(groups), columns)
                        x, y = col*width//columns, row*height//rows
                        tile_w, tile_h = (col+1)*width//columns-x, (row+1)*height//rows-y
                        data_image = panel.render(tile_w, tile_h, stamp, start)
                        canvas[y:y+tile_h, x:x+tile_w] = cv2.resize(data_image, (tile_w, tile_h), interpolation=cv2.INTER_AREA)
                        mapping.extend(panel.mapping(stamp))
                    writer.write(canvas)
                    log.writerow(mapping)
                    if i % progress_step == 0:
                        print(f"Combined video: {100*i/frame_count:.0f}% ({len(feeds)} tiles)", flush=True)
        finally:
            # Attempt every decoder cleanup even if encoder finalization fails.
            with ExitStack() as cleanup:
                for clip in all_clips:
                    cleanup.callback(clip.close)
                if writer is not None:
                    cleanup.callback(writer.release)
        result = {"file": output.name, "frame_times": sidecar.name, "frames": frame_count,
                  "fps": fps, "width": width, "height": height, "rows": rows, "columns": columns,
                  "feeds": feeds, "start_lsl": start, "stop_lsl": end,
                  "timing": "See per-video calibration; hold within clips, blank outside recorded intervals",
                  "calibration": [c.calibration for c in all_clips],
                  "uncalibrated_videos": missing_calibration,
                  "lsl_panel": panel.report() if panel else None}
        manifest.setdefault("combined_videos", []).append(result)
        temporary_manifest = Path(temp_dir) / "session.json"
        temporary_manifest.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        # Stage all three files before publishing. The session lock protects
        # filename allocation and the manifest read/modify/write operation.
        temporary_csv.rename(sidecar)
        try:
            temporary_video.rename(output)
            try:
                temporary_manifest.replace(manifest_file)
            except BaseException:
                output.unlink()
                raise
        except BaseException:
            sidecar.unlink()
            raise
    print(f"Saved combined video: {output}", flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session", type=Path)
    parser.add_argument("--fps", type=float, default=30)
    parser.add_argument("--width", type=int, default=1920)
    parser.add_argument("--height", type=int, default=1080)
    parser.add_argument("--require-calibration", action="store_true", help="refuse arrival-time-only sources")
    parser.add_argument("--no-lsl-panel", action="store_true", help="export camera tiles only")
    parser.add_argument("--lsl-window", type=float, default=4., help="seconds of scrolling LSL history (default: 4)")
    args = parser.parse_args()
    result = combine_session(args.session, args.fps, args.width, args.height, args.require_calibration,
                             include_lsl=not args.no_lsl_panel, lsl_window=args.lsl_window)
    if result is None:
        print("No recorded videos in this session.")


if __name__ == "__main__":
    main()
