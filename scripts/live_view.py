"""Live display only: bounded snapshots, reusable artists, no acquisition I/O."""
from __future__ import annotations

import math
import time

import numpy as np
from pylsl import local_clock

REFRESH_INTERVAL = .08


def trace_envelope(times, values, max_points):
    """Bound plotted vertices, preserving each time bin's extrema and gaps."""
    if len(times) <= max_points:
        return times, values
    width = math.ceil(len(times) / max(1, max_points // 2))
    count = math.ceil(len(times) / width)
    padded = np.full(count * width, np.nan)
    padded[:len(values)] = values
    bins = padded.reshape(count, width)
    finite = np.isfinite(bins)
    low = np.where(finite, bins, np.inf).argmin(axis=1)
    high = np.where(finite, bins, -np.inf).argmax(axis=1)
    indices = (np.sort(np.column_stack([low, high]), axis=1)
               + np.arange(count)[:, None] * width).ravel()
    indices = np.minimum(indices, len(times)-1)
    result = values[indices].copy()
    # A non-finite input breaks the trace; never draw across a missing interval.
    present = np.arange(count*width).reshape(count, width) < len(values)
    gaps = np.any(present & ~finite, axis=1)
    result[np.repeat(gaps, 2)] = np.nan
    return times[indices], result


class LiveViewer:
    def __init__(self, session, flash, gaze_overlay):
        import matplotlib.pyplot as plt
        from matplotlib.widgets import Button

        self.session, self.flash, self.gaze_overlay = session, flash, gaze_overlay
        self.plt = plt
        self.selected = None
        self.keys = []
        self.names = []
        if session.args.simulate or not session.args.no_gopro:
            count = max(session.args.gopro_count, len(session.gopro_targets))
            self.names.extend(f"GoPro_{i+1}" for i in range(count))
        if session.args.simulate or not session.args.no_neon:
            self.names.append("Neon_Scene")
        count = len(self.names) + 2
        self.figure = plt.figure(figsize=(16, 3.2*math.ceil(count/3)))
        self.canvas = self.figure.canvas
        self.blit = bool(self.canvas.supports_blit)
        self.background = None
        self.shapes = {}
        self.frame_keys = {}
        self.gaze_size = None
        self.channel_count = None
        grid = self.figure.add_gridspec(math.ceil(count/3), 3)
        axes = [self.figure.add_subplot(grid[i//3, i%3]) for i in range(count-1)]
        axes.append(self.figure.add_subplot(grid[(count-1)//3, (count-1)%3:]))
        self.camera_axes = axes[:len(self.names)]
        self.images = []
        for name, ax in zip(self.names, self.camera_axes):
            self.images.append(ax.imshow(np.zeros((360, 640, 3), np.uint8), interpolation="nearest"))
            ax.set_title(name + " | waiting", fontsize=9)
            ax.axis("off")
        self.gaze_ax, self.eeg_ax = axes[-2:]
        self.gaze_ax.set(title="Neon gaze (scene pixels)", xlabel="x (pixels)", ylabel="y (pixels)",
                         xlim=(0, 640), ylim=(480, 0))
        self.gaze_line, = self.gaze_ax.plot([], [], ".-", markersize=3, linewidth=.5)
        self.eeg_ax.set(title="Waiting for LSL data", xlabel="seconds before now", ylabel="channel offset",
                        xlim=(-session.args.window, 0), ylim=(-1, 1))
        self.eeg_lines = []
        # Keep the animated heading inside an Axes so toolbar/savefig exports
        # include it too (figure-level animated text is omitted by Matplotlib).
        header = self.figure.add_axes([.02, .93, .96, .065])
        header.axis("off")
        self.heading = header.text(.5, .8, "", ha="center", va="top", fontsize=10,
                                   transform=header.transAxes)
        self.artists = [*self.images, *[ax.title for ax in self.camera_axes],
                        self.gaze_line, self.eeg_ax.title, self.heading]
        for artist in self.artists:
            artist.set_animated(self.blit)
        self.figure.subplots_adjust(bottom=.20, hspace=.4, wspace=.28)
        self.buttons = []
        actions = [(label, lambda label=label: session.marker(label))
                   for label in ("Baseline", "Stimulus On", "Stimulus Off", "Response")]
        actions += [("Next LSL", self.next_stream), ("Stop", session.request_stop)]
        for i, (label, action) in enumerate(actions):
            ax = self.figure.add_axes([.08+i*.145, .03, .13, .045])
            button = Button(ax, label, useblit=False)
            button.on_clicked(lambda _event, action=action: self._action(action))
            self.buttons.append(button)
        for i, (label, action) in enumerate([
                ("GoPros: START ALL", session.start_gopros), ("GoPros: STOP ALL", session.stop_gopros),
                ("SYNC FLASH", flash.start)]):
            ax = self.figure.add_axes([.14+i*.25, .09, .23, .045])
            button = Button(ax, label, useblit=False)
            button.on_clicked(lambda _event, action=action: self._action(action))
            self.buttons.append(button)
        self.connections = [
            self.canvas.mpl_connect("draw_event", self._on_draw),
            self.canvas.mpl_connect("resize_event", self._invalidate),
            self.canvas.mpl_connect("close_event", lambda _event: self._action(session.request_stop)),
        ]

    def _action(self, action):
        if self.session.stop.is_set():
            return
        try:
            action()
        except Exception as exc:
            self.session.fail("Viewer control", exc)

    def next_stream(self):
        if self.keys:
            index = self.keys.index(self.selected) if self.selected in self.keys else -1
            self.selected = self.keys[(index+1) % len(self.keys)]

    def _invalidate(self, _event=None):
        self.background = None

    def _draw_artists(self):
        for artist in self.artists:
            if artist.get_visible():
                self.figure.draw_artist(artist)

    def _on_draw(self, event):
        if event.canvas is not self.canvas:
            return
        if self.canvas.is_saving():
            # Saving can temporarily change renderer size/DPI. Rebuild the
            # on-screen cache before the next update, including after failures.
            self._invalidate()
        elif self.blit:
            self.background = self.canvas.copy_from_bbox(self.figure.bbox)
            self._draw_artists()

    def draw(self):
        if not self.blit or self.background is None:
            self.canvas.draw()
        else:
            self.canvas.restore_region(self.background)
            self._draw_artists()
            self.canvas.blit(self.figure.bbox)

    def update(self):
        # Only the selected signal and gaze need sample copies. Stream names
        # remain available for selection without copying every hidden history.
        frames, series, status, labels = self.session.snapshot({self.selected, "Neon_Gaze"})
        now = local_clock()
        gaze_samples = series.get("Neon_Gaze", [])
        gaze_stamp = gaze_samples[-1][0] if gaze_samples else None
        for name, ax, image in zip(self.names, self.camera_axes, self.images):
            detail = (status.get("Neon", status.get("Neon scene", "")) if name == "Neon_Scene"
                      else status.get(name, ""))
            if name not in frames:
                ax.title.set_text(name + " | " + (detail or "waiting"))
                continue
            stamp, bgr, source, size = frames[name]
            key = (stamp, gaze_stamp if name == "Neon_Scene" else None)
            if self.frame_keys.get(name) != key:
                if name == "Neon_Scene":
                    bgr = self.gaze_overlay(bgr, source, size, gaze_samples)
                h, w = bgr.shape[:2]
                if self.shapes.get(name) != (w, h):
                    image.set_extent((0, w, h, 0))
                    ax.set(xlim=(0, w), ylim=(h, 0))
                    self.shapes[name] = (w, h)
                    self._invalidate()
                image.set_data(bgr[..., ::-1])
                self.frame_keys[name] = key
            age = max(0, now-stamp)
            suffix = " | " + detail if detail.startswith("ERROR:") else ""
            ax.title.set_text(f"{name} | age {age:.1f}s{suffix}")
        size = frames["Neon_Scene"][3] if "Neon_Scene" in frames else (640, 480)
        if size != self.gaze_size:
            self.gaze_ax.set(xlim=(0, size[0]), ylim=(size[1], 0))
            self.gaze_size = size
            self._invalidate()
        gaze = [v for t, v in gaze_samples if 0 <= now-t < 2 and len(v) >= 3
                and np.isfinite(v[:3]).all() and v[2] > 0
                and 0 <= v[0] < size[0] and 0 <= v[1] < size[1]]
        if gaze:
            data = np.asarray(gaze)
            self.gaze_line.set_data(data[:, 0], data[:, 1])
        else:
            self.gaze_line.set_data([], [])
        self.keys = sorted((key for key in labels if key != "Neon_Gaze"),
                           key=lambda key: ("EEG" not in labels[key].upper(), key))
        if self.selected not in self.keys:
            self.selected = next(iter(self.keys), None)
        title = labels.get(self.selected, "Waiting for LSL data")
        self.eeg_ax.title.set_text(f"{title} | {len(self.keys)} numeric streams | Next LSL to switch")
        samples = [(t, v) for t, v in series.get(self.selected, [])
                   if 0 <= now-t < self.session.args.window]
        self._update_traces(samples, now)
        # Status text may lag by one update while a writer holds its lock; the
        # display must not wait on disk I/O just to update the heading.
        if self.session.lock.acquire(blocking=False):
            try:
                clip = self.session.gopro_clips[-1] if self.session.gopro_clips else None
                state = ("GoPros REC: " + clip["title"] if clip and clip["stop_lsl"] is None else
                         "GoPros: waiting for cameras" if self.session.gopro_auto_pending else "GoPros: preview only")
                mode = "SIMULATION" if self.session.args.simulate else "RECORDING"
                self.heading.set_text(f"{mode} | {self.session.path.name} | errors: {len(self.session.errors)}\n{state}")
            finally:
                self.session.lock.release()

    def _update_traces(self, samples, now):
        if not samples:
            for line in self.eeg_lines:
                line.set_data([], [])
            return
        times = np.asarray([t for t, _ in samples]) - now
        data = np.asarray([v for _, v in samples], dtype=float)
        finite = np.isfinite(data)
        data = np.where(finite, data, np.nan)
        centers = np.zeros(data.shape[1])
        valid_columns = finite.any(axis=0)
        centers[valid_columns] = np.nanmedian(data[:, valid_columns], axis=0)
        centered = data-centers
        valid = np.abs(centered[finite])
        spacing = max(1, np.percentile(valid, 95)*3) if len(valid) else 1
        if self.channel_count != data.shape[1]:
            while len(self.eeg_lines) < data.shape[1]:
                line, = self.eeg_ax.plot([], [], linewidth=.6, animated=self.blit)
                self.eeg_lines.append(line)
                self.artists.append(line)
            self.channel_count = data.shape[1]
            self.eeg_ax.set_ylim(-1, self.channel_count)
            self.eeg_ax.set_yticks(np.arange(self.channel_count), [f"Ch {i+1}" for i in range(self.channel_count)])
            self._invalidate()
        budget = max(64, min(1200, int(self.eeg_ax.bbox.width)*2))
        for ch, line in enumerate(self.eeg_lines):
            if ch < self.channel_count:
                # Normalizing the old shared spacing keeps identical relative
                # amplitudes while allowing stable axes and cached backgrounds.
                line.set_data(*trace_envelope(times, centered[:, ch]/spacing+ch, budget))
            else:
                line.set_data([], [])

    def run(self, deadline):
        self.plt.show(block=False)
        next_refresh = 0
        while (not self.session.stop.is_set() and time.monotonic() < deadline
               and self.plt.fignum_exists(self.figure.number)):
            self.flash.tick()
            now = time.monotonic()
            if now >= next_refresh:
                self.update()
                self.draw()
                next_refresh = now + REFRESH_INTERVAL
            # Service buttons and flashes between renders, without accumulating
            # redraw jobs when a slow machine misses its refresh interval.
            self.canvas.start_event_loop(max(.001, min(.01, next_refresh-time.monotonic())))

    def close(self):
        try:
            self.flash.close()
        finally:
            for connection in self.connections:
                self.canvas.mpl_disconnect(connection)
            self.plt.close(self.figure)
