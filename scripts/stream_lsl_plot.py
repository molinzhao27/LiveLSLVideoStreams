"""Live scrolling plot of the LSL streams that LabRecorder is recording.

LabRecorder writes XDF in buffered chunks and only finalizes the file when you
stop recording, so a growing .xdf on disk is not a reliable live source. This
script instead subscribes to the same LSL streams LabRecorder is subscribed to;
both can consume a stream at once, so you can run this during a recording
without disturbing it.

Some senders (notably the Pupil Labs Neon relay) stamp samples in their own epoch
rather than the LSL clock, which puts the data far outside the plotted window.
Streams whose timestamps are implausibly far from now are realigned to arrival
time for display; the console says so when that happens.

Everything it subscribes to is also written to its own XDF file under
Molin/recordings/, named recording_<date>_<time>.xdf, so a session is saved even
though this is not LabRecorder. Recorded timestamps are the originals, untouched
by the display realignment above, and every channel is stored regardless of which
ones are plotted. The file is finalized when you close the plot window or press
Ctrl+C. Pass --no-record to skip writing.

Examples:
    python scripts/stream_lsl_plot.py                       # plot + record every stream
    python scripts/stream_lsl_plot.py --list                # show streams and channel labels, then exit
    python scripts/stream_lsl_plot.py --no-plot             # record only, no window
    python scripts/stream_lsl_plot.py --no-record           # plot only, nothing saved
    python scripts/stream_lsl_plot.py --name gaze           # one stream by name (substring, any case)
    python scripts/stream_lsl_plot.py --label pilot01       # tag the generated filename
    python scripts/stream_lsl_plot.py --name gaze --channels "gaze x,gaze y"
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

from session_layout import PACKAGE_ROOT

import numpy as np
from pylsl import StreamInlet, local_clock, resolve_streams

from xdf_writer import XdfWriter

RECORDING_DIR = PACKAGE_ROOT / "recordings"

CF_STRING = 3
OFFSET_REFRESH_S = 5.0
# Past this gap between a sample's timestamp and now, assume the sender is stamping
# in a foreign epoch (UTC seconds, device uptime, ...) rather than the LSL clock.
REALIGN_THRESHOLD_S = 5.0


def safe_time_correction(inlet: StreamInlet, timeout: float = 2.0) -> float:
    """Clock offset between the sender and us; 0.0 if the sender does not answer."""
    try:
        return float(inlet.time_correction(timeout=timeout))
    except Exception:
        return 0.0


def select_channels(labels: list[str], total: int, wanted: str | None, limit: int) -> list[int]:
    """Channel indices to plot, chosen by index or by label substring."""
    if not wanted:
        return list(range(min(total, limit)))

    picked: list[int] = []
    for token in (t.strip() for t in wanted.split(",") if t.strip()):
        if token.isdigit():
            idx = int(token)
            if 0 <= idx < total:
                picked.append(idx)
            continue
        for idx, label in enumerate(labels):
            if token.lower() in label.lower() and idx not in picked:
                picked.append(idx)
    return picked or list(range(min(total, limit)))


class StreamBuffer:
    """Ring buffer holding the last `window` seconds of one numeric LSL stream."""

    def __init__(self, inlet: StreamInlet, window: float, max_channels: int, channels: str | None):
        info = inlet.info()
        self.inlet = inlet
        self.name = info.name()
        self.type = info.type()
        self.srate = info.nominal_srate() or 100.0
        self.total_channels = info.channel_count()
        self.window = window
        self.hostname = info.hostname()
        self.n_received = 0

        self.info_xml = info.as_xml()
        self.channel_format = info.channel_format()
        self.recorder: XdfWriter | None = None
        self.stream_id: int | None = None

        all_labels = self._channel_labels(info)
        self.ch_idx = select_channels(all_labels, self.total_channels, channels, max_channels)
        self.n_channels = len(self.ch_idx)
        self.labels = [
            all_labels[i] if i < len(all_labels) else f"ch{i}" for i in self.ch_idx
        ]

        capacity = max(int(self.srate * window), 16)
        self.data = np.full((capacity, self.n_channels), np.nan)
        self.times = np.full(capacity, np.nan)

        # Senders on another machine (eye trackers often are) stamp samples with
        # their own clock; without this offset the data lands far outside the window.
        self.offset = safe_time_correction(inlet)
        self._offset_due = local_clock() + OFFSET_REFRESH_S
        # Extra shift for senders that stamp in a non-LSL epoch; set on first data.
        self.align = 0.0
        self.realigned = False

    @staticmethod
    def _channel_labels(info) -> list[str]:
        labels: list[str] = []
        try:
            chan = info.desc().child("channels").child("channel")
            while not chan.empty():
                labels.append(chan.child_value("label") or f"ch{len(labels)}")
                chan = chan.next_sibling()
        except Exception:
            pass
        return labels

    def attach_recorder(self, writer: XdfWriter) -> None:
        self.recorder = writer
        self.stream_id = writer.add_stream(
            self.info_xml, self.channel_format, self.total_channels
        )
        writer.write_clock_offset(self.stream_id, local_clock(), self.offset)

    def pull(self) -> int:
        """Drain everything currently queued; returns the number of new samples."""
        if local_clock() >= self._offset_due:
            self.offset = safe_time_correction(self.inlet)
            self._offset_due = local_clock() + OFFSET_REFRESH_S
            if self.recorder is not None:
                self.recorder.write_clock_offset(self.stream_id, local_clock(), self.offset)

        samples, stamps = self.inlet.pull_chunk(timeout=0.0)
        if not samples:
            return 0

        # Record every channel with untouched timestamps; display gets the subset.
        if self.recorder is not None:
            self.recorder.write_samples(self.stream_id, stamps, samples)

        chunk = np.asarray(samples, dtype=float)[:, self.ch_idx]
        stamps = np.asarray(stamps, dtype=float) + self.offset
        self.n_received += chunk.shape[0]

        now = local_clock()
        if abs(stamps[-1] + self.align - now) > REALIGN_THRESHOLD_S:
            self.align = now - stamps[-1]
            if not self.realigned:
                self.realigned = True
                print(
                    f"    {self.name}: timestamps are {self.align:+.1f} s from the LSL "
                    f"clock; realigning to arrival time for display."
                )
        stamps = stamps + self.align

        # Keep only the newest `capacity` samples if the chunk overflows the buffer.
        if chunk.shape[0] >= self.data.shape[0]:
            chunk, stamps = chunk[-self.data.shape[0] :], stamps[-self.data.shape[0] :]

        n = chunk.shape[0]
        self.data = np.roll(self.data, -n, axis=0)
        self.times = np.roll(self.times, -n)
        self.data[-n:] = chunk
        self.times[-n:] = stamps
        return n


class MarkerBuffer:
    """Timestamps and text of recent events from a string-valued LSL stream."""

    def __init__(self, inlet: StreamInlet, window: float):
        info = inlet.info()
        self.inlet = inlet
        self.name = info.name()
        self.info_xml = info.as_xml()
        self.channel_format = info.channel_format()
        self.total_channels = info.channel_count()
        self.window = window
        self.events: list[tuple[float, str]] = []
        self.n_received = 0
        self.offset = safe_time_correction(inlet)
        self._offset_due = local_clock() + OFFSET_REFRESH_S
        self.recorder: XdfWriter | None = None
        self.stream_id: int | None = None

    def attach_recorder(self, writer: XdfWriter) -> None:
        self.recorder = writer
        self.stream_id = writer.add_stream(
            self.info_xml, self.channel_format, self.total_channels
        )
        writer.write_clock_offset(self.stream_id, local_clock(), self.offset)

    def pull(self) -> None:
        if local_clock() >= self._offset_due:
            self.offset = safe_time_correction(self.inlet)
            self._offset_due = local_clock() + OFFSET_REFRESH_S
            if self.recorder is not None:
                self.recorder.write_clock_offset(self.stream_id, local_clock(), self.offset)

        samples, stamps = self.inlet.pull_chunk(timeout=0.0)
        if samples and self.recorder is not None:
            self.recorder.write_samples(self.stream_id, stamps, samples)

        for value, stamp in zip(samples, stamps):
            text = value[0] if isinstance(value, (list, tuple)) and value else str(value)
            self.events.append((float(stamp) + self.offset, str(text)))
        self.n_received += len(samples)
        cutoff = local_clock() - self.window * 2
        self.events = [e for e in self.events if e[0] >= cutoff]


def generate_path(out_dir: Path, label: str) -> Path:
    """recordings/recording_<date>_<time>[_label].xdf"""
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
    safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in label).strip("-")
    return out_dir / (f"recording_{stamp}" + (f"_{safe}" if safe else "") + ".xdf")


def discover(name: str | None, stype: str | None, timeout: float):
    infos = resolve_streams(wait_time=timeout)
    # Substring, case-insensitive: stream names like "Tobii Gaze (Screen)" are awkward to type.
    if name:
        infos = [i for i in infos if name.lower() in i.name().lower()]
    if stype:
        infos = [i for i in infos if stype.lower() in i.type().lower()]
    return infos


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--name", help="only subscribe to this stream name")
    parser.add_argument("--type", dest="stype", help="only subscribe to this stream type, e.g. EEG")
    parser.add_argument("--window", type=float, default=10.0, help="seconds of history to show")
    parser.add_argument("--max-channels", type=int, default=16, help="channels to draw per stream")
    parser.add_argument(
        "--channels",
        help="comma-separated channel indices or label substrings, e.g. 'gaze x,gaze y'",
    )
    parser.add_argument("--interval", type=int, default=50, help="redraw interval in ms")
    parser.add_argument("--timeout", type=float, default=5.0, help="seconds to search for streams")
    parser.add_argument("--list", action="store_true", help="list available streams and exit")
    parser.add_argument(
        "--status-every", type=float, default=5.0, help="seconds between sample-count reports (0 to disable)"
    )
    parser.add_argument("--no-record", action="store_true", help="plot only, do not write an XDF file")
    parser.add_argument("--no-plot", action="store_true", help="record only, no plot window")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=RECORDING_DIR,
        help=f"folder for recordings (default: {RECORDING_DIR})",
    )
    parser.add_argument("--label", default="", help="extra text in the generated filename")
    args = parser.parse_args(argv)

    print(f"Resolving LSL streams ({args.timeout:g}s)...")
    infos = discover(args.name, args.stype, args.timeout)
    if not infos:
        print(
            "No matching LSL streams found. Start your acquisition software (the same "
            "streams LabRecorder lists) and try again.",
            file=sys.stderr,
        )
        return 1

    for info in infos:
        print(
            f"  {info.name():<24} type={info.type():<12} "
            f"channels={info.channel_count():<4} srate={info.nominal_srate():g} Hz "
            f"format={info.channel_format()} host={info.hostname()}"
        )
    if args.list:
        # resolve_streams returns a header without <desc>; open an inlet to read labels.
        for info in infos:
            if info.channel_format() == CF_STRING:
                continue
            try:
                full = StreamInlet(info).info(timeout=2.0)
                labels = StreamBuffer._channel_labels(full)
            except Exception:
                labels = []
            if labels:
                print(f"\n  {info.name()} channels:")
                for idx, label in enumerate(labels):
                    print(f"    {idx:>3}  {label}")
        return 0

    buffers: list[StreamBuffer] = []
    markers: list[MarkerBuffer] = []
    for info in infos:
        inlet = StreamInlet(info, max_buflen=int(max(args.window, 1)), recover=True)
        if info.channel_format() == CF_STRING:
            print(f"  -> {info.name()} is a string stream; drawing it as event markers.")
            markers.append(MarkerBuffer(inlet, args.window))
        else:
            buf = StreamBuffer(inlet, args.window, args.max_channels, args.channels)
            print(f"  -> {buf.name} on {buf.hostname}, clock offset {buf.offset:+.4f} s")
            buffers.append(buf)

    if not buffers and not markers:
        print("No usable streams to record or plot.", file=sys.stderr)
        return 1

    writer = None
    if not args.no_record:
        out_path = generate_path(args.out_dir, args.label)
        writer = XdfWriter(out_path)
        for source in [*buffers, *markers]:
            source.attach_recorder(writer)
        print(f"\nRecording to {out_path}")

    try:
        if args.no_plot:
            return run_headless(buffers, markers, args)
        if not buffers:
            print(
                "Only marker streams found; nothing continuous to plot. "
                "Use --no-plot to record them anyway.",
                file=sys.stderr,
            )
            return 1
        return run_plot(buffers, markers, args)
    finally:
        if writer is not None:
            writer.close()
            total = sum(writer.sample_counts.values())
            size_mb = writer.path.stat().st_size / 1e6
            print(f"\nSaved {writer.path}  ({total} samples, {size_mb:.2f} MB)")


def run_headless(buffers: list[StreamBuffer], markers: list[MarkerBuffer], args) -> int:
    """Record without a plot window until interrupted."""
    print("Recording... press Ctrl+C to stop.")
    next_status = local_clock() + (args.status_every or 5.0)
    try:
        while True:
            for m in markers:
                m.pull()
            for b in buffers:
                b.pull()
            now = local_clock()
            if args.status_every and now >= next_status:
                parts = [f"{s.name}={s.n_received}" for s in [*buffers, *markers]]
                print(f"[{now:.1f}] samples: " + "  ".join(parts))
                next_status = now + args.status_every
            time.sleep(0.01)
    except KeyboardInterrupt:
        print("\nStopping.")
    return 0


def run_plot(buffers: list[StreamBuffer], markers: list[MarkerBuffer], args) -> int:
    import matplotlib.pyplot as plt
    from matplotlib.animation import FuncAnimation

    fig, axes = plt.subplots(
        len(buffers), 1, sharex=True, figsize=(12, 2.6 * len(buffers)), squeeze=False
    )
    fig.suptitle("Live LSL streams - close window to stop", fontsize=10)

    lines: list[list] = []
    for ax, buf in zip(axes[:, 0], buffers):
        buf_lines = []
        for ch in range(buf.n_channels):
            label = buf.labels[ch] if ch < len(buf.labels) else f"ch{ch}"
            (line,) = ax.plot([], [], linewidth=0.7, label=label)
            buf_lines.append(line)
        lines.append(buf_lines)

        hidden = buf.total_channels - buf.n_channels
        title = f"{buf.name} ({buf.type}) - {buf.srate:g} Hz"
        if hidden > 0:
            title += f"  [showing {buf.n_channels} of {buf.total_channels} channels]"
        ax.set_title(title, fontsize=9)
        ax.set_ylabel("amplitude")
        ax.set_xlim(-args.window, 0)
        if buf.n_channels <= 12:
            ax.legend(fontsize=6, loc="upper right", ncol=2)

    axes[-1, 0].set_xlabel("seconds before now")
    marker_artists: list = []
    status = {"due": local_clock() + args.status_every}

    def report(now: float) -> None:
        parts = [f"{b.name}={b.n_received}" for b in buffers]
        parts += [f"{m.name}={m.n_received}" for m in markers]
        print(f"[{now:.1f}] samples received: " + "  ".join(parts))
        for b in buffers:
            if b.n_received == 0:
                print(f"    {b.name}: resolved but no data arriving (sender not pushing?)")

    def update(_frame):
        now = local_clock()
        for m in markers:
            m.pull()

        artists = []
        for ax, buf, buf_lines in zip(axes[:, 0], buffers, lines):
            buf.pull()
            valid = np.isfinite(buf.times)
            if not valid.any():
                continue

            t = buf.times[valid] - now  # negative seconds, 0 == now
            data = buf.data[valid]
            for ch, line in enumerate(buf_lines):
                line.set_data(t, data[:, ch])
            artists.extend(buf_lines)

            # Autoscale y to the visible data with a small margin.
            lo, hi = np.nanmin(data), np.nanmax(data)
            if np.isfinite(lo) and np.isfinite(hi):
                pad = (hi - lo) * 0.1 or 1.0
                ax.set_ylim(lo - pad, hi + pad)

        for artist in marker_artists:
            artist.remove()
        marker_artists.clear()
        for ax in axes[:, 0]:
            for m in markers:
                for stamp, _text in m.events:
                    offset = stamp - now
                    if -args.window <= offset <= 0:
                        marker_artists.append(
                            ax.axvline(offset, color="red", alpha=0.35, linewidth=0.8)
                        )
        artists.extend(marker_artists)

        if args.status_every and now >= status["due"]:
            report(now)
            status["due"] = now + args.status_every
        return artists

    # Assigning to a name keeps the animation from being garbage collected.
    anim = FuncAnimation(fig, update, interval=args.interval, blit=False, cache_frame_data=False)
    fig.tight_layout()
    plt.show()
    del anim
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
