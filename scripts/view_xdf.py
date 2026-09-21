"""View XDF recordings saved by the LabRecorder app.

By default this searches the LabRecorder study root (~/Documents/CurrentStudy and
its OneDrive-redirected twin), recursing through the sub-*/ses-*/<modality>/
folders that LabRecorder creates, prints a summary of every stream it finds, and
plots the continuous streams with marker streams overlaid.

With no arguments it loads only the newest recording it finds.

Examples:
    python scripts/view_xdf.py                          # summarize + plot the newest recording
    python scripts/view_xdf.py --all                    # every file found
    python scripts/view_xdf.py --list                   # just list the files
    python scripts/view_xdf.py --no-plot                # summaries only
    python scripts/view_xdf.py path/to/recording.xdf    # one specific file

To watch data live while LabRecorder is recording, use stream_lsl_plot.py instead:
an XDF file on disk is only complete once the recording stops.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from session_layout import PACKAGE_ROOT

import numpy as np
import pyxdf

CANDIDATE_ROOTS = [
    # Recordings made by stream_lsl_plot.py, alongside this script.
    PACKAGE_ROOT / "recordings",
    Path.home() / "Documents" / "CurrentStudy",
    Path.home() / "OneDrive" / "Documents" / "CurrentStudy",
    Path.home() / "Documents" / "LabRecorder" / "CurrentStudy",
]


def default_roots() -> list[Path]:
    """LabRecorder study roots that exist on this machine."""
    env_root = os.environ.get("XDF_ROOT")
    roots = [Path(env_root)] if env_root else list(CANDIDATE_ROOTS)
    # OneDrive can redirect Documents anywhere; pick up that copy too.
    onedrive = os.environ.get("OneDrive") or os.environ.get("OneDriveCommercial")
    if onedrive:
        roots.append(Path(onedrive) / "Documents" / "CurrentStudy")
    return [r for r in dict.fromkeys(roots) if r.is_dir()]


def find_xdf_files(target: Path | None) -> list[Path]:
    if target is not None:
        if target.is_file():
            return [target]
        if not target.is_dir():
            raise SystemExit(f"Not a file or directory: {target}")
        roots = [target]
    else:
        roots = default_roots()
        if not roots:
            raise SystemExit(
                "Could not find a LabRecorder study folder. Looked in:\n  "
                + "\n  ".join(str(p) for p in CANDIDATE_ROOTS)
                + "\nPass a path explicitly or set XDF_ROOT."
            )

    files: list[Path] = []
    for root in roots:
        files.extend(p for p in root.rglob("*.xdf") if p.is_file())
        files.extend(p for p in root.rglob("*.xdfz") if p.is_file())
    return sorted(set(files), key=lambda p: p.stat().st_mtime)


def stream_info(stream: dict) -> dict:
    info = stream["info"]
    data = stream["time_series"]
    stamps = np.asarray(stream["time_stamps"])

    def first(key: str, default: str = "") -> str:
        value = info.get(key) or [default]
        return value[0] if value else default

    channels: list[str] = []
    try:
        desc = info["desc"][0]
        for chan in desc["channels"][0]["channel"]:
            label = (chan.get("label") or [""])[0]
            unit = (chan.get("unit") or [""])[0]
            channels.append(f"{label} [{unit}]" if unit else label)
    except (KeyError, IndexError, TypeError):
        pass

    is_marker = isinstance(data, list)
    n_samples = len(data) if is_marker else data.shape[0]

    # pyxdf stores effective_srate as a bare float alongside the XML-derived lists.
    srate = info.get("effective_srate", 0.0)
    if isinstance(srate, list):
        srate = srate[0] if srate else 0.0

    return {
        "name": first("name", "<unnamed>"),
        "type": first("type"),
        "source_id": first("source_id"),
        "format": first("channel_format"),
        "n_channels": int(first("channel_count", "0") or 0),
        "nominal_srate": float(first("nominal_srate", "0") or 0.0),
        "effective_srate": float(srate or 0.0),
        "channels": channels,
        "n_samples": n_samples,
        "t_start": float(stamps[0]) if stamps.size else float("nan"),
        "t_end": float(stamps[-1]) if stamps.size else float("nan"),
        "is_marker": is_marker,
        "data": data,
        "stamps": stamps,
    }


def print_summary(path: Path, streams: list[dict], header: dict) -> None:
    size_mb = path.stat().st_size / 1e6
    print("=" * 78)
    print(f"{path}")
    print(f"  {size_mb:.2f} MB | {len(streams)} stream(s)")
    version = header.get("info", {}).get("version", ["?"])
    print(f"  XDF version {version[0]}")

    t0 = min((s["t_start"] for s in streams if np.isfinite(s["t_start"])), default=0.0)

    for idx, s in enumerate(streams, 1):
        duration = s["t_end"] - s["t_start"] if np.isfinite(s["t_start"]) else float("nan")
        kind = "markers" if s["is_marker"] else "continuous"
        print(f"\n  [{idx}] {s['name']}  ({s['type'] or 'no type'}, {kind})")
        print(
            f"      channels={s['n_channels']}  samples={s['n_samples']}  "
            f"format={s['format']}  source={s['source_id']}"
        )
        print(
            f"      srate: nominal={s['nominal_srate']:g} Hz  "
            f"effective={s['effective_srate']:.3f} Hz"
        )
        print(
            f"      time: {s['t_start'] - t0:.3f} s -> {s['t_end'] - t0:.3f} s "
            f"({duration:.3f} s relative to earliest stream)"
        )
        if s["channels"]:
            shown = ", ".join(s["channels"][:12])
            more = "" if len(s["channels"]) <= 12 else f", ... (+{len(s['channels']) - 12})"
            print(f"      labels: {shown}{more}")
        if s["is_marker"] and s["n_samples"]:
            for stamp, value in zip(s["stamps"][:8], s["data"][:8]):
                text = value[0] if isinstance(value, (list, np.ndarray)) and len(value) else value
                print(f"        {stamp - t0:8.3f} s  {text}")
            if s["n_samples"] > 8:
                print(f"        ... (+{s['n_samples'] - 8} more markers)")
        elif not s["is_marker"] and s["n_samples"]:
            arr = np.asarray(s["data"], dtype=float)
            with np.errstate(invalid="ignore"):
                print(
                    f"      values: min={np.nanmin(arr):.4g}  max={np.nanmax(arr):.4g}  "
                    f"mean={np.nanmean(arr):.4g}"
                )
    print()


def plot_file(path: Path, streams: list[dict], max_points: int, max_channels: int) -> None:
    import matplotlib.pyplot as plt

    continuous = [s for s in streams if not s["is_marker"] and s["n_samples"]]
    markers = [s for s in streams if s["is_marker"] and s["n_samples"]]
    if not continuous:
        print(f"  (no continuous data to plot in {path.name})")
        return

    t0 = min(s["t_start"] for s in streams if np.isfinite(s["t_start"]))
    fig, axes = plt.subplots(
        len(continuous), 1, sharex=True, figsize=(12, 2.6 * len(continuous)), squeeze=False
    )

    for ax, s in zip(axes[:, 0], continuous):
        data = np.asarray(s["data"], dtype=float)
        t = s["stamps"] - t0
        step = max(1, data.shape[0] // max_points)
        data, t = data[::step], t[::step]

        frame_clock = s["type"] == "VideoFrameClock"
        # These samples contain a frame counter and optionally Unix seconds.
        # Plotting epoch-sized seconds against the counter flattens the latter.
        # Image pixels are in the companion MP4, not in the XDF frame stream.
        n_show = 1 if frame_clock else min(data.shape[1], max_channels)
        # Offset channels vertically so a multi-channel stream stays readable.
        spread = np.nanmedian(np.nanstd(data[:, :n_show], axis=0))
        offset = 4 * spread if spread and np.isfinite(spread) else 0.0
        for ch in range(n_show):
            label = s["channels"][ch] if ch < len(s["channels"]) else f"ch{ch}"
            ax.plot(t, data[:, ch] - ch * offset, linewidth=0.6, label=label)

        for m in markers:
            for stamp in m["stamps"]:
                ax.axvline(stamp - t0, color="red", alpha=0.25, linewidth=0.8)

        hidden = data.shape[1] - n_show
        title = (f"{s['name']} - {s['n_samples']:,} frame timestamps (images in MP4)" if frame_clock
                 else f"{s['name']} ({s['type']}) - {s['effective_srate']:.1f} Hz")
        if hidden > 0 and not frame_clock:
            title += f"  [showing {n_show} of {data.shape[1]} channels]"
        ax.set_title(title, fontsize=9)
        ax.set_ylabel("frame number" if frame_clock else "amplitude")
        if n_show <= 12:
            ax.legend(fontsize=6, loc="upper right", ncol=2)

    axes[-1, 0].set_xlabel("time since recording start (s)")
    fig.suptitle(path.name, fontsize=10)
    fig.tight_layout()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("path", nargs="?", type=Path, help="XDF file or folder to scan")
    parser.add_argument("--list", action="store_true", help="only list discovered files")
    parser.add_argument("--all", action="store_true", help="load every file found, not just the newest")
    parser.add_argument("--no-plot", action="store_true", help="print summaries without plotting")
    parser.add_argument("--max-points", type=int, default=20000, help="points per channel when plotting")
    parser.add_argument("--max-channels", type=int, default=16, help="channels to draw per stream")
    args = parser.parse_args(argv)

    files = find_xdf_files(args.path)
    if not files:
        print("No .xdf files found.")
        return 1

    print(f"Found {len(files)} XDF file(s):")
    for f in files:
        print(f"  {f}  ({f.stat().st_size / 1e6:.2f} MB)")
    print()
    if args.list:
        return 0

    if not args.all:
        # find_xdf_files sorts by mtime, so the newest recording is last.
        files = files[-1:]
        print("Loading newest recording only (pass --all for every file).\n")

    plotted = False
    for path in files:
        try:
            raw_streams, header = pyxdf.load_xdf(str(path), dejitter_timestamps=True)
        except Exception as exc:  # corrupt or partially-written recordings are common
            print(f"!! Failed to load {path}: {exc}\n", file=sys.stderr)
            continue

        streams = [stream_info(s) for s in raw_streams]
        streams.sort(key=lambda s: (s["is_marker"], s["name"]))
        print_summary(path, streams, header)

        if not args.no_plot:
            plot_file(path, streams, args.max_points, args.max_channels)
            plotted = True

    if plotted:
        import matplotlib.pyplot as plt

        plt.show()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
