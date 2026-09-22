"""Publish GoPro camera status, and optionally webcam frame timing, to LSL.

Two independent publishers, either or both:

  Status (--status, on by default)
      Polls each USB camera a few times a second and pushes recording state,
      battery, storage and encoding duration onto one numeric LSL stream per
      camera. Cheap, works while the camera records to its SD card, and gives
      you a record of what the camera was doing at every moment of the session.

  Webcam frames (--webcam)
      Puts each camera into webcam mode, receives its MPEG-TS stream over the
      USB link, and pushes one LSL sample per frame carrying the frame index.
      Because the frame is stamped as it arrives on the PC, video and LSL share
      a clock and no sync flash is needed for coarse alignment. Optionally
      writes the frames to an .mp4 next to the XDF recordings.

Webcam mode and SD-card recording are mutually exclusive: a camera in webcam
mode streams instead of recording. Choose per session.

Run this alongside stream_lsl_plot.py (or LabRecorder) and these streams land in
the XDF automatically.

Examples:
    python scripts/gopro_lsl.py                          # status only, all USB cameras
    python scripts/gopro_lsl.py --webcam                 # status + frame timing
    python scripts/gopro_lsl.py --webcam --record-video  # also save mp4 per camera
"""

from __future__ import annotations

import argparse
import math
import socket
import threading
import time
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

from session_layout import PACKAGE_ROOT

from pylsl import StreamInfo, StreamOutlet, local_clock

from gopro_control import GoProHttp, discover_usb_cameras

RECORDING_DIR = PACKAGE_ROOT / "recordings"

# Open GoPro status id -> (channel label, unit). Ids vary a little by model, so
# anything missing is published as 0 rather than breaking the stream layout.
STATUS_CHANNELS: list[tuple[int, str, str]] = [
    (10, "recording", "bool"),
    (8, "busy", "bool"),
    (6, "system_hot", "bool"),
    (70, "battery", "percent"),
    (13, "encoding_duration", "s"),
    (35, "video_remaining", "s"),
    (54, "sd_remaining", "kB"),
]


def udp_probe(port: int, seconds: float = 3.0, bind_ip: str = "0.0.0.0") -> tuple[int, int]:
    """Count UDP packets and bytes arriving on `port`.

    Separates "the camera is not sending / the firewall is eating it" from
    "packets arrive but OpenCV cannot decode them", which need different fixes.

    Bind to a specific interface when several cameras share a port: each camera
    streams to its own USB subnet, so the host address keeps them apart.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    packets = total_bytes = 0
    try:
        sock.bind((bind_ip, port))
        sock.settimeout(0.5)
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                data, _addr = sock.recvfrom(65535)
            except socket.timeout:
                continue
            packets += 1
            total_bytes += len(data)
    finally:
        sock.close()
    return packets, total_bytes


def _make_outlet(name: str, stype: str, channels: list[tuple[str, str]], srate: float, source: str) -> StreamOutlet:
    info = StreamInfo(
        name=name,
        type=stype,
        channel_count=len(channels),
        nominal_srate=srate,
        channel_format="float32",
        source_id=source,
    )
    desc = info.desc().append_child("channels")
    for label, unit in channels:
        chan = desc.append_child("channel")
        chan.append_child_value("label", label)
        chan.append_child_value("unit", unit)
    return StreamOutlet(info)


class StatusPublisher(threading.Thread):
    """Polls one camera's state and publishes it as a numeric LSL stream."""

    def __init__(self, camera: GoProHttp, rate_hz: float, stop_event: threading.Event):
        super().__init__(daemon=True)
        self.camera = camera
        self.period = 1.0 / rate_hz
        self.stop_event = stop_event
        self.n_published = 0
        self.outlet = _make_outlet(
            name=f"GoPro_{camera.label.replace('/', '_')}_Status",
            stype="CameraStatus",
            channels=[(label, unit) for _id, label, unit in STATUS_CHANNELS],
            srate=rate_hz,
            source=f"gopro-status-{camera.base_url}",
        )

    def run(self) -> None:
        while not self.stop_event.is_set():
            started = local_clock()
            try:
                status = self.camera.raw_status()
                sample = [float(status.get(str(sid), 0) or 0) for sid, _l, _u in STATUS_CHANNELS]
                self.outlet.push_sample(sample, started)
                self.n_published += 1
            except Exception:
                # A transient USB or HTTP hiccup should not kill the publisher.
                pass
            self.stop_event.wait(max(0.0, self.period - (local_clock() - started)))


class WebcamPublisher(threading.Thread):
    """Receives a camera's webcam stream and timestamps every frame into LSL."""

    def __init__(
        self,
        camera: GoProHttp,
        port: int,
        stop_event: threading.Event,
        record_path: Path | None,
        resolution: int | None,
        stall_timeout: float = 10.0,
    ):
        super().__init__(daemon=False)
        self.camera = camera
        self.port = port
        self.stop_event = stop_event
        self.record_path = record_path
        self.resolution = resolution
        self.stall_timeout = stall_timeout
        self.n_frames = 0
        self.error: str | None = None
        self.outlet = _make_outlet(
            name=f"GoPro_{camera.label.replace('/', '_')}_Frames",
            stype="VideoFrameClock",
            channels=[("frame_index", "count")],
            srate=0,
            source=f"gopro-frames-{camera.base_url}",
        )

    def run(self) -> None:
        import cv2

        capture = writer = None
        try:
            started = self.camera.webcam_start_auto(port=self.port, resolution=self.resolution)
            # The camera may have ignored our port request and used its default.
            self.port = started["port"]
            if self.stop_event.is_set():
                return
            # Bind immediately: probing this UDP port first consumes startup
            # headers needed by the decoder. Keep probes in diagnosis only.
            bind_ip = self.camera.host_ip or "0.0.0.0"
            url = f"udp://@{bind_ip}:{self.port}?overrun_nonfatal=1&fifo_size=1000000&timeout=3000000"
            capture = cv2.VideoCapture(url, cv2.CAP_FFMPEG, [
                cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 10000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 3000])
            if not capture.isOpened():
                raise RuntimeError(f"No decodable video at {bind_ip}:{self.port}; check USB and inbound UDP firewall rules")
            last_frame_at = time.monotonic()
            shape = None
            while not self.stop_event.is_set():
                # grab() returns as soon as the frame lands; stamp before the
                # slower retrieve() so the timestamp tracks arrival, not decode.
                grabbed = capture.grab()
                stamp = local_clock()
                ok, frame = capture.retrieve() if grabbed else (False, None)
                if not ok:
                    if time.monotonic() - last_frame_at > self.stall_timeout:
                        raise RuntimeError(f"No decodable frame for {self.stall_timeout:g}s after {self.n_frames} frames")
                    self.stop_event.wait(.01)
                    continue
                if self.record_path is not None:
                    if writer is None:
                        shape = frame.shape
                        height, width = frame.shape[:2]
                        writer = cv2.VideoWriter(
                            str(self.record_path),
                            cv2.VideoWriter_fourcc(*"mp4v"),
                            30.0,
                            (width, height),
                        )
                        if not writer.isOpened():
                            raise RuntimeError(f"Could not open MP4 writer: {self.record_path}")
                    if frame.shape != shape:
                        raise RuntimeError("Video resolution changed during recording")
                    writer.write(frame)
                self.outlet.push_sample([float(self.n_frames)], stamp)
                self.n_frames += 1
                last_frame_at = time.monotonic()
        except Exception as exc:
            self.error = str(exc)
        finally:
            try:
                with ExitStack() as cleanup:
                    cleanup.callback(self.camera.webcam_stop)
                    if writer is not None:
                        cleanup.callback(writer.release)
                    if capture is not None:
                        cleanup.callback(capture.release)
            except Exception as exc:
                detail = f"cleanup failed: {exc}"
                self.error = f"{self.error}; {detail}" if self.error else detail


def diagnose_webcam(
    cameras: list[GoProHttp],
    base_port: int,
    resolution: int | None,
    try_disable_wired: bool = False,
) -> int:
    """Walk the webcam pipeline one stage at a time and report where it stops."""
    ok = True
    for idx, camera in enumerate(cameras):
        port = base_port + idx
        print(f"\n=== {camera.label} on port {port} (host {camera.host_ip}) ===")

        try:
            before = camera.webcam_status()
            print(f"  webcam status before start: {before}")
        except Exception as exc:
            print(f"  webcam status unavailable: {exc}")

        try:
            started = camera.webcam_start_auto(port=port, resolution=resolution)
            port = started["port"]
            print(f"  webcam/start accepted using {started['variant']} -> port {port}")
        except Exception as exc:
            print(f"  webcam/start FAILED: {exc}")
            if try_disable_wired:
                print("  retrying with USB control disabled...")
                try:
                    camera.set_wired_control(False)
                    time.sleep(1.5)
                    started = camera.webcam_start_auto(port=port, resolution=resolution)
                    port = started["port"]
                    print(f"  accepted after disabling USB control ({started['variant']})")
                except Exception as exc2:
                    print(f"  still failing: {exc2}")
                    ok = False
                    continue
            else:
                ok = False
                continue

        time.sleep(2.0)
        try:
            after = camera.webcam_status()
            print(f"  webcam status after start:  {after}")
            if after.get("error"):
                print(f"  camera reports error code {after['error']}")
                ok = False
        except Exception as exc:
            print(f"  webcam status unavailable: {exc}")

        bind_ip = camera.host_ip or "0.0.0.0"
        packets, total_bytes = udp_probe(port, seconds=4.0, bind_ip=bind_ip)
        print(f"  UDP probe on {bind_ip}:{port}: {packets} packets, {total_bytes} bytes in 4s")
        if packets == 0:
            print(
                "  -> nothing arriving. Most likely Windows Firewall is blocking\n"
                "     inbound UDP for python.exe. Allow it for Private AND Public,\n"
                "     or test with the firewall briefly off."
            )
            ok = False
        else:
            try:
                import cv2

                url = f"udp://@{bind_ip}:{port}?overrun_nonfatal=1&fifo_size=50000000&timeout=5000000"
                capture = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
                if capture.isOpened() and capture.grab():
                    _ok, frame = capture.retrieve()
                    shape = frame.shape if _ok else "no frame"
                    print(f"  OpenCV decoded a frame: {shape}")
                else:
                    print("  -> packets arrive but OpenCV could not decode them.")
                    ok = False
                capture.release()
            except ImportError:
                print("  OpenCV not installed; skipped decode test (pip install opencv-python)")

        try:
            camera.webcam_stop()
        except Exception:
            pass

    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--no-status", dest="status", action="store_false", help="skip status streams")
    parser.add_argument("--status-hz", type=float, default=2.0, help="status poll rate")
    parser.add_argument("--webcam", action="store_true", help="stream frames and publish frame timing")
    parser.add_argument("--record-video", action="store_true", help="also write an mp4 per camera")
    parser.add_argument("--resolution", type=int, help="webcam resolution code (model specific)")
    parser.add_argument("--base-port", type=int, default=8554, help="first UDP port; one per camera")
    parser.add_argument("--out-dir", type=Path, default=RECORDING_DIR, help="folder for mp4 files")
    parser.add_argument(
        "--diagnose-webcam",
        action="store_true",
        help="test the webcam pipeline stage by stage and exit",
    )
    parser.add_argument(
        "--try-disable-wired",
        action="store_true",
        help="during diagnosis, retry webcam start with USB control off "
        "(last resort: this also silences the HTTP API until a power cycle)",
    )
    args = parser.parse_args(argv)
    if not math.isfinite(args.status_hz) or args.status_hz <= 0:
        parser.error("--status-hz must be positive and finite")
    if not 1 <= args.base_port <= 65535:
        parser.error("--base-port must be in 1..65535")
    if args.record_video and not args.webcam:
        parser.error("--record-video requires --webcam")

    print("Looking for USB cameras...")
    cameras = discover_usb_cameras()
    if not cameras:
        print("No USB cameras found. Run 'python scripts/gopro_control.py' to diagnose.")
        return 1
    print(f"Found {len(cameras)}: " + ", ".join(c.label for c in cameras))
    if args.base_port + len(cameras) - 1 > 65535:
        parser.error("Not enough UDP ports for the discovered cameras")

    if args.diagnose_webcam:
        return diagnose_webcam(
            cameras, args.base_port, args.resolution, args.try_disable_wired
        )

    stop_event = threading.Event()
    workers: list[threading.Thread] = []
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")

    if args.status:
        for camera in cameras:
            workers.append(StatusPublisher(camera, args.status_hz, stop_event))

    if args.webcam:
        for idx, camera in enumerate(cameras):
            path = None
            if args.record_video:
                args.out_dir.mkdir(parents=True, exist_ok=True)
                safe = camera.label.replace("/", "_")
                path = args.out_dir / f"video_{stamp}_{safe}.mp4"
            workers.append(
                WebcamPublisher(camera, args.base_port + idx, stop_event, path, args.resolution)
            )

    if not workers:
        print("Nothing to do; --no-status was given without --webcam.")
        return 1

    for worker in workers:
        worker.start()

    print(f"\nPublishing {len(workers)} LSL stream(s). Start your recording now.")
    print("Press Ctrl+C to stop.\n")
    try:
        while True:
            time.sleep(5.0)
            parts = []
            for worker in workers:
                if isinstance(worker, StatusPublisher):
                    parts.append(f"{worker.camera.label} status={worker.n_published}")
                else:
                    detail = worker.error or f"frames={worker.n_frames}"
                    parts.append(f"{worker.camera.label} {detail}")
            print("  " + "   ".join(parts))
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        stop_event.set()
        for worker in workers:
            worker.join()
    failed = [worker for worker in workers if isinstance(worker, WebcamPublisher) and worker.error]
    for worker in failed:
        print(f"{worker.camera.label}: {worker.error}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
