"""Measure the real viewer with synthetic feeds; never connect to devices.

python scripts/benchmark_viewer.py --seconds 6 --output recordings/viewer-baseline.json
Use --backend MacOSX (macOS) or --backend TkAgg (Windows) to include GUI costs.
The default Agg backend measures rendering without opening a window.
blit_megapixels_per_update is what TkAgg copies into Tk each refresh; on
Windows that copy, not reported as update work, can dominate the frame time.
"""
from __future__ import annotations

import argparse
import json
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import numpy as np


def benchmark(seconds=6, backend="Agg", streams=12, channels=8, snapshot=None):
    import matplotlib
    matplotlib.use(backend, force=True)
    import matplotlib.pyplot as plt
    import record_session as app
    from matplotlib.backend_bases import FigureCanvasBase

    intervals, work, blitted = [], [], []
    previous = pending = None
    with tempfile.TemporaryDirectory(prefix="lsl_viewer_benchmark_") as folder:
        session = app.Session(app.parse_args([
            "--simulate", "--view", "--no-combined-video", "--out-dir", folder]))
        session.gopro_auto_pending = False
        labels = ["Cyton_EEG", *[f"External_EEG_{i}" for i in range(1, streams)]]
        frequencies = np.arange(channels) + 8
        base = app.local_clock()
        seed_times = base + np.arange(-2500, 0) / 250
        seed_values = (25 * np.sin((seed_times-base)[:, None] * frequencies * 2*np.pi)).tolist()
        for label in labels:
            session.preview_data(label, seed_values, seed_times)
        frame = np.zeros((360, 640, 3), np.uint8)
        frame[:, :, 0] = np.arange(640, dtype=np.uint16) % 256
        frame[:, :, 1] = (np.arange(360, dtype=np.uint16) % 256)[:, None]
        camera_names = [f"GoPro_{i}" for i in range(1, 5)] + ["Neon_Scene"]

        def publish():
            sample = 0
            while not session.stop.is_set():
                now = app.local_clock()
                end = int((now-base)*250)
                stamps = base + np.arange(sample, end) / 250
                values = (25*np.sin((stamps-base)[:, None]*frequencies*2*np.pi)).tolist()
                for label in labels:
                    session.preview_data(label, values, stamps)
                # Neon gaze arrives near 200 Hz, one sample per LSL push.
                for stamp in base + np.arange(sample*4//5, end*4//5) / 200:
                    source = 1_700_000_000 + stamp-base
                    session.preview_data("Neon_Gaze", [[320 + 100*np.sin(stamp-base), 180, 1, source]], [stamp])
                sample = end
                source = 1_700_000_000 + now-base
                image = np.roll(frame, int((now-base)*60), axis=1)
                for name in camera_names:
                    session.preview_frame(name, image, now, source)
                session.stop.wait(1/30)

        original_snapshot = session.snapshot
        original_event_loop = FigureCanvasBase.start_event_loop
        original_close = plt.close

        def counted_blit(canvas, bbox=None):
            box = canvas.figure.bbox if bbox is None else bbox
            if work:
                blitted.append(box.width*box.height)
            return original_blit(canvas, bbox)

        def timed_snapshot(*args, **kwargs):
            nonlocal previous, pending
            now = time.perf_counter()
            if previous is not None:
                intervals.append(now-previous)
            previous = pending = now
            return original_snapshot(*args, **kwargs)

        def timed_event_loop(canvas, timeout=0):
            nonlocal pending
            if pending is not None:
                work.append(time.perf_counter()-pending)
                pending = None
            return original_event_loop(canvas, timeout)

        def close_with_snapshot(figure=None):
            if snapshot and hasattr(figure, "savefig"):
                Path(snapshot).parent.mkdir(parents=True, exist_ok=True)
                if hasattr(figure.canvas, "buffer_rgba"):
                    from matplotlib.image import imsave
                    # Inspect the displayed buffer, including blits, instead of
                    # doing a fresh render that could conceal a cache defect.
                    imsave(snapshot, np.asarray(figure.canvas.buffer_rgba()))
                else:
                    figure.savefig(snapshot)
            return original_close(figure)

        # Native canvases may override the event loop, so instrument their class.
        probe = plt.figure()
        canvas_type = type(probe.canvas)
        original_event_loop = canvas_type.start_event_loop
        original_blit = canvas_type.blit
        plt.close(probe)
        session.spawn("Benchmark feeds", publish)
        try:
            with patch.object(session, "snapshot", timed_snapshot), \
                    patch.object(canvas_type, "start_event_loop", timed_event_loop), \
                    patch.object(canvas_type, "blit", counted_blit), \
                    patch.object(plt, "close", close_with_snapshot):
                app.run_view(session, time.monotonic()+seconds)
        finally:
            session.close()
        if session.errors:
            raise RuntimeError(f"Benchmark producer failed: {session.errors}")
    # Exclude initial layout and font-cache warmup.
    work, intervals = work[2:], intervals[2:]
    if min(len(work), len(intervals)) < 5:
        raise RuntimeError("Too few updates measured; increase --seconds")
    return {
        "backend": backend, "seconds": seconds, "cameras": 5,
        "numeric_streams": streams, "channels_per_stream": channels,
        "samples_per_second": 250, "history_seconds": 10,
        "updates": len(work), "update_work_median_ms": float(np.median(work)*1000),
        "update_work_p95_ms": float(np.percentile(work, 95)*1000),
        "update_interval_p95_ms": float(np.percentile(intervals, 95)*1000),
        "updates_per_second": float(1/np.median(intervals)),
        "blit_megapixels_per_update": float(np.sum(blitted)/1e6/len(work)),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=6)
    parser.add_argument("--backend", default="Agg")
    parser.add_argument("--streams", type=int, default=12)
    parser.add_argument("--channels", type=int, default=8)
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not np.isfinite(args.seconds) or args.seconds < 2 or min(args.streams, args.channels) < 1:
        parser.error("Use at least two seconds and positive stream/channel counts")
    result = benchmark(args.seconds, args.backend, args.streams, args.channels, args.snapshot)
    text = json.dumps(result, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text+"\n", encoding="utf-8")
    print(text)
