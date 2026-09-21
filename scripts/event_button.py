"""A small always-on-top window of buttons that mark events during a recording.

Each click does two things: it sends the event to the Neon Companion device over
the Pupil Labs real-time API (so it is saved inside the Neon recording), and it
pushes the same label onto an LSL marker stream (so it is captured by
LabRecorder and by stream_lsl_plot.py in the XDF).

The two paths are independent on purpose. Neon only stores events while a
recording is running on the phone, and the network call can fail; the LSL stream
keeps working regardless, so a click is never silently lost.

With --gopro it also drives a GoPro over the Open GoPro HTTP API and adds a
SYNC FLASH button. The flash is what actually aligns the video: wireless shutter
commands jitter by 100-500 ms, so fire a flash burst at the start and end of each
session and match the white frames in the video to the SYNC_FLASH markers. Using
both ends also corrects the camera's clock drift.

Start this BEFORE you start recording, so the marker stream exists when
LabRecorder builds its stream list.

Examples:
    python scripts/event_button.py
    python scripts/event_button.py --events "Baseline,Cue,Response"
    python scripts/event_button.py --address 192.168.1.42      # skip Neon discovery
    python scripts/event_button.py --no-neon                   # LSL markers only
    python scripts/event_button.py --gopro                     # camera access point
    python scripts/event_button.py --gopro-usb-auto            # every camera on the USB hub
    python scripts/event_button.py --gopro-usb C3471234567890  # specific camera(s) by serial
    python scripts/event_button.py --gopro --gopro-url https://172.20.1.51 \
        --cohn-user gopro --cohn-password secret       # COHN on HERO12/13
"""

from __future__ import annotations

import argparse
import queue
import threading
import time
import tkinter as tk
from datetime import datetime
from tkinter import ttk

DEFAULT_EVENTS = ["Baseline", "Stimulus On", "Stimulus Off", "Response", "Break"]
LSL_STREAM_NAME = "EventButton"


class EventSender:
    """Delivers an event label to Neon and to an LSL marker outlet."""

    def __init__(self, use_lsl: bool = True, use_neon: bool = True, stream_name: str = LSL_STREAM_NAME):
        self.use_neon = use_neon
        self.device = None
        self.device_label = "not connected"
        self.outlet = None
        self.farm = None  # GoProFarm, set by connect_cameras

        if use_lsl:
            from pylsl import StreamInfo, StreamOutlet

            info = StreamInfo(
                name=stream_name,
                type="Markers",
                channel_count=1,
                nominal_srate=0,
                channel_format="string",
                source_id=f"{stream_name}-pc-button",
            )
            self.outlet = StreamOutlet(info)

    def connect(self, address: str | None, port: int, timeout: float) -> str:
        from pupil_labs.realtime_api.simple import Device, discover_one_device

        if address:
            self.device = Device(address=address, port=port)
        else:
            self.device = discover_one_device(max_search_duration_seconds=timeout)
        if self.device is None:
            raise RuntimeError("no Neon device found; is the Companion app open on the same network?")

        self.device_label = f"{self.device.phone_name} ({self.device.phone_ip})"
        return self.device_label

    def send(self, name: str, unix_ns: int, lsl_time: float) -> str:
        outcomes = []

        if self.outlet is not None:
            try:
                self.outlet.push_sample([name], lsl_time)
                outcomes.append("LSL ok")
            except Exception as exc:
                outcomes.append(f"LSL failed ({exc})")

        if not self.use_neon:
            pass
        elif self.device is None:
            outcomes.append("Neon not connected")
        else:
            try:
                # Stamp with click time, not arrival time, so network lag does not shift it.
                self.device.send_event(name, event_timestamp_unix_ns=unix_ns)
                outcomes.append("Neon ok")
            except Exception as exc:
                outcomes.append(f"Neon failed ({exc})")

        return ", ".join(outcomes)

    def connect_cameras(self, args) -> str:
        from gopro_control import GoProFarm, GoProHttp, discover_usb_cameras, usb_base_url

        if args.gopro_usb_auto:
            cameras = discover_usb_cameras()
            if not cameras:
                raise RuntimeError(
                    "no USB cameras found; check the cable, the powered hub, and that "
                    "each camera is powered on"
                )
        else:
            urls = (
                [usb_base_url(s) for s in args.gopro_usb.split(",") if s.strip()]
                if args.gopro_usb
                else [args.gopro_url]
            )
            cameras = []
            for url in urls:
                # COHN serves HTTPS with a self-signed camera certificate.
                camera = GoProHttp(
                    base_url=url,
                    cohn_user=args.cohn_user,
                    cohn_password=args.cohn_password,
                    verify=not url.startswith("https"),
                    wired=args.gopro_wired,
                )
                camera.connect()
                cameras.append(camera)

        self.farm = GoProFarm(cameras)
        return f"{len(cameras)} camera(s): " + ", ".join(self.farm.labels())

    def close(self) -> None:
        if self.device is not None:
            try:
                self.device.close()
            except Exception:
                pass


class EventButtonApp:
    def __init__(self, root: tk.Tk, sender: EventSender, args):
        self.root = root
        self.sender = sender
        self.args = args
        self.jobs: queue.Queue = queue.Queue()
        self.results: queue.Queue = queue.Queue()

        root.title("Event Marker")
        root.attributes("-topmost", bool(args.topmost))
        root.minsize(340, 560)

        self.status = tk.StringVar(value="Neon: connecting...")
        self.camera_status = tk.StringVar(value="GoPro: connecting..." if args.gopro else "")
        header = ttk.Frame(root, padding=(10, 8))
        header.pack(fill="x")
        self.status_dot = tk.Canvas(header, width=12, height=12, highlightthickness=0)
        self.status_dot.pack(side="left", padx=(0, 6))
        self._dot = self.status_dot.create_oval(2, 2, 11, 11, fill="#c8a800", outline="")
        ttk.Label(header, textvariable=self.status).pack(side="left")
        ttk.Button(header, text="Reconnect", width=10, command=self.request_connect).pack(side="right")
        if args.gopro:
            ttk.Label(root, textvariable=self.camera_status, padding=(28, 0, 10, 4)).pack(anchor="w")

        body = ttk.Frame(root, padding=10)
        body.pack(fill="both", expand=True)

        ttk.Label(body, text="Events (keys 1-9)").pack(anchor="w")
        for idx, name in enumerate(args.event_list, start=1):
            text = f"{idx}.  {name}" if idx <= 9 else name
            ttk.Button(body, text=text, command=lambda n=name: self.fire(n)).pack(
                fill="x", pady=2, ipady=6
            )
            if idx <= 9:
                root.bind(str(idx), lambda _e, n=name: self.hotkey(n))

        ttk.Separator(body).pack(fill="x", pady=8)
        ttk.Button(body, text="SYNC FLASH  (F)", command=self.sync_flash).pack(
            fill="x", pady=2, ipady=8
        )
        root.bind("f", lambda _e: self.hotkey_action(self.sync_flash))
        root.bind("F", lambda _e: self.hotkey_action(self.sync_flash))

        if args.gopro:
            gp = ttk.Frame(body)
            gp.pack(fill="x", pady=(4, 0))
            ttk.Button(gp, text="REC start (all)", command=lambda: self.gopro("start")).pack(
                side="left", fill="x", expand=True, padx=(0, 3), ipady=4
            )
            ttk.Button(gp, text="REC stop (all)", command=lambda: self.gopro("stop")).pack(
                side="left", fill="x", expand=True, padx=(3, 0), ipady=4
            )

        ttk.Separator(body).pack(fill="x", pady=8)
        ttk.Label(body, text="Custom event (Enter to send)").pack(anchor="w")
        row = ttk.Frame(body)
        row.pack(fill="x", pady=(2, 8))
        self.entry = ttk.Entry(row)
        self.entry.pack(side="left", fill="x", expand=True)
        self.entry.bind("<Return>", lambda _e: self.fire_custom())
        ttk.Button(row, text="Send", width=8, command=self.fire_custom).pack(side="left", padx=(6, 0))

        ttk.Label(body, text="Log (newest first)").pack(anchor="w")
        self.log = tk.Listbox(body, height=10, font=("Consolas", 9))
        self.log.pack(fill="both", expand=True, pady=(2, 0))

        threading.Thread(target=self._worker, daemon=True).start()
        self.root.after(100, self._drain)
        if args.neon:
            self.request_connect()
        else:
            self.set_status("Neon disabled; LSL markers only", "#4a90d9")
        if args.gopro:
            self.jobs.put(("connect_camera", None))
            self._keep_alive()

    def set_status(self, text: str, color: str) -> None:
        self.status.set(text)
        self.status_dot.itemconfig(self._dot, fill=color)

    def add_log(self, text: str) -> None:
        self.log.insert(0, text)
        if self.log.size() > 200:
            self.log.delete(200, tk.END)

    def _clear_pending(self, name: str) -> None:
        """Drop the oldest unresolved line for this event, not just the top row."""
        for i in range(self.log.size() - 1, -1, -1):
            line = self.log.get(i)
            if line.endswith("...") and line.rstrip(". ").endswith(name):
                self.log.delete(i)
                return

    def _keep_alive(self) -> None:
        """The camera closes its Wi-Fi link after about a minute of silence."""
        self.jobs.put(("keepalive", None))
        self.root.after(30000, self._keep_alive)

    def request_connect(self) -> None:
        self.set_status("Neon: connecting...", "#c8a800")
        self.jobs.put(("connect", None))

    def hotkey(self, name: str) -> None:
        # Digits typed into the custom-event box must not trigger a button.
        if self.root.focus_get() is self.entry:
            return
        self.fire(name)

    def hotkey_action(self, action) -> None:
        if self.root.focus_get() is self.entry:
            return
        action()

    def fire(self, name: str, unix_ns: int | None = None, lsl_time: float | None = None) -> None:
        """Called on the UI thread: stamp immediately, deliver in the background."""
        from pylsl import local_clock

        unix_ns = time.time_ns() if unix_ns is None else unix_ns
        lsl_time = local_clock() if lsl_time is None else lsl_time
        self.add_log(f"{datetime.now():%H:%M:%S}  {name}  ...")
        self.jobs.put(("send", (name, unix_ns, lsl_time)))

    def sync_flash(self) -> None:
        """Flash the screen white so the video can be aligned to the marker stream.

        The timestamp is taken right after the repaint is forced, so it reflects
        when the screen actually went white rather than when the click happened.
        """
        from pylsl import local_clock

        flashes = self.args.flashes
        top = tk.Toplevel(self.root)
        top.attributes("-fullscreen", True)
        top.attributes("-topmost", True)
        top.configure(bg="black")
        top.update()

        for i in range(flashes):
            top.configure(bg="white")
            top.update()
            lsl_time, unix_ns = local_clock(), time.time_ns()
            self.fire(f"SYNC_FLASH {i + 1}/{flashes}", unix_ns, lsl_time)
            time.sleep(self.args.flash_on / 1000.0)
            top.configure(bg="black")
            top.update()
            time.sleep(self.args.flash_off / 1000.0)

        top.destroy()
        self.root.lift()

    def gopro(self, action: str) -> None:
        from pylsl import local_clock

        self.add_log(f"{datetime.now():%H:%M:%S}  GoPro {action}  ...")
        self.jobs.put(("gopro", (action, time.time_ns(), local_clock())))

    def fire_custom(self) -> None:
        name = self.entry.get().strip()
        if name:
            self.fire(name)
            self.entry.delete(0, tk.END)

    def _worker(self) -> None:
        while True:
            kind, payload = self.jobs.get()
            if kind == "connect":
                try:
                    label = self.sender.connect(self.args.address, self.args.port, self.args.timeout)
                    self.results.put(("connected", label))
                except Exception as exc:
                    self.results.put(("failed", str(exc)))
            elif kind == "connect_camera":
                try:
                    self.results.put(("camera_connected", self.sender.connect_cameras(self.args)))
                except Exception as exc:
                    self.results.put(("camera_failed", str(exc)))
            elif kind == "keepalive":
                if self.sender.farm is not None:
                    self.sender.farm.keep_alive_all()
            elif kind == "send":
                name, unix_ns, lsl_time = payload
                outcome = self.sender.send(name, unix_ns, lsl_time)
                self.results.put(("sent", (name, outcome)))
            elif kind == "gopro":
                action, unix_ns, lsl_time = payload
                self._do_gopro(action, unix_ns, lsl_time)

    def _do_gopro(self, action: str, unix_ns: int, lsl_time: float) -> None:
        farm = self.sender.farm
        label = f"GoPro {action}"
        if farm is None or len(farm) == 0:
            self.results.put(("sent", (label, "no cameras connected")))
            return

        results = farm.start_all() if action == "start" else farm.stop_all()
        detail = "; ".join(f"{name}: {outcome}" for name, outcome in sorted(results.items()))

        # Marker carries the command time, which is only accurate to ~0.5 s;
        # the sync flash is what actually aligns the video.
        sent = self.sender.send(f"GOPRO_{action.upper()} {detail}", unix_ns, lsl_time)
        self.results.put(("sent", (label, f"{detail}; {sent}")))

    def _drain(self) -> None:
        while True:
            try:
                kind, text = self.results.get_nowait()
            except queue.Empty:
                break
            if kind == "connected":
                self.set_status(f"Neon: {text}", "#3aa757")
            elif kind == "failed":
                self.set_status(f"Neon: {text}", "#c0392b")
                self.add_log(f"{datetime.now():%H:%M:%S}  connect failed: {text}")
            elif kind == "camera_connected":
                self.camera_status.set(f"GoPro: {text}")
                self.add_log(f"{datetime.now():%H:%M:%S}  GoPro connected: {text}")
            elif kind == "camera_failed":
                self.camera_status.set(f"GoPro: {text}")
                self.add_log(f"{datetime.now():%H:%M:%S}  GoPro connect failed: {text}")
            elif kind == "sent":
                name, outcome = text
                self._clear_pending(name)
                self.add_log(f"{datetime.now():%H:%M:%S}  {name}  ->  {outcome}")
        self.root.after(100, self._drain)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--events", default=",".join(DEFAULT_EVENTS), help="comma-separated button labels")
    parser.add_argument("--address", help="Neon phone IP; skips discovery")
    parser.add_argument("--port", type=int, default=8080, help="Neon real-time API port")
    parser.add_argument("--timeout", type=float, default=10.0, help="seconds to search for the device")
    parser.add_argument("--no-neon", dest="neon", action="store_false", help="do not talk to Neon")
    parser.add_argument("--no-lsl", dest="lsl", action="store_false", help="do not open an LSL marker stream")
    parser.add_argument("--stream-name", default=LSL_STREAM_NAME, help="LSL marker stream name")
    parser.add_argument("--no-topmost", dest="topmost", action="store_false", help="allow other windows on top")
    parser.add_argument("--gopro", action="store_true", help="enable GoPro start/stop buttons")
    parser.add_argument("--gopro-url", default="http://10.5.5.9:8080", help="camera base URL")
    parser.add_argument(
        "--gopro-usb",
        metavar="SERIALS",
        help="comma-separated camera serials to control over USB (Connections > Camera Info)",
    )
    parser.add_argument(
        "--gopro-usb-auto",
        action="store_true",
        help="find every USB-attached camera automatically; best for multi-camera rigs",
    )
    parser.add_argument("--cohn-user", help="COHN username (HERO12/13 on your own network)")
    parser.add_argument("--cohn-password", help="COHN password")
    parser.add_argument("--flashes", type=int, default=3, help="white flashes per sync burst")
    parser.add_argument("--flash-on", type=float, default=120, help="flash duration in ms")
    parser.add_argument("--flash-off", type=float, default=180, help="gap between flashes in ms")
    args = parser.parse_args(argv)

    args.event_list = [e.strip() for e in args.events.split(",") if e.strip()]
    if not args.event_list:
        parser.error("no event labels given")

    args.gopro_wired = bool(args.gopro_usb or args.gopro_usb_auto)
    if args.gopro_wired:
        args.gopro = True

    sender = EventSender(use_lsl=args.lsl, use_neon=args.neon, stream_name=args.stream_name)
    if args.lsl:
        print(f"LSL marker stream '{args.stream_name}' is live; start your recording now.")

    root = tk.Tk()
    app = EventButtonApp(root, sender, args)
    try:
        root.mainloop()
    finally:
        sender.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
