"""Raspberry Pi camera node: record one USB GoPro on the Pi and serve the laptop.

The GoPro's webcam stream (H.264 in MPEG-TS over its USB network link) is saved
on this Pi byte for byte, in segments. Each frame's camera timestamp (PTS) and
its arrival time on this Pi's clock go to frames.csv and to an LSL stream. The
same packets are forwarded to the laptop for its live preview, so Wi-Fi
problems only affect the preview, never the saved recording.

Run on the Pi (see PI_NODE_SETUP.md):
    python3 scripts/gopro_node.py --name cam1
Try it without a camera by replaying any saved MPEG-TS file:
    python3 scripts/gopro_node.py --name sim1 --simulate stream.ts

HTTP API (isolated recording network only; there is no authentication):
    GET  /status                 node, camera and recording health
    GET  /clock                  this node's clock, for laptop offset pings
    POST /start?session=S&slot=GoPro_1&preview_port=P[&preview_host=IP]
    POST /blink[?reason=manual]  emit one coded 3-pulse GPIO LED sync burst
    POST /stop
    GET  /recordings             finished and active recordings with file sizes
    GET  /recordings/ID/FILE     download (supports "Range: bytes=N-")
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import queue
import re
import shutil
import signal
import socket
import struct
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from ts_frames import PTS_HZ, TsIndexer, index_files

try:
    from pylsl import StreamInfo, StreamOutlet, local_clock
    LSL_ERROR = None
except Exception as exc:  # liblsl missing: still record; the laptop's HTTP pings map the clock
    StreamInfo = StreamOutlet = None
    local_clock = time.monotonic  # liblsl's local_clock is CLOCK_MONOTONIC on Linux too
    LSL_ERROR = str(exc)

VERSION = 2
NAME_RE = re.compile(r"^[\w.-]{1,160}$")
FRAME_COLUMNS = ["frame_index", "pts_ticks", "arrival_node_clock", "byte_offset", "segment", "keyframe"]
CLOCK_NOTE = "pylsl.local_clock() of this node (CLOCK_MONOTONIC seconds on Linux)"
# Distinct ON/OFF pulse durations (seconds) prevent periodic alias matches in calibration.
LED_DURATIONS = (0.18, 0.24, 0.30, 0.18, 0.24, 0.30)
DEFAULT_LED_GPIO = 17  # BCM GPIO17 (physical Pin 11, directly beside GND Pin 9)


def parse_roi(text):
    if text is None:
        return None
    parts = [int(p.strip()) for p in str(text).split(",")]
    if len(parts) != 4 or parts[0] < 0 or parts[1] < 0 or parts[2] < 4 or parts[3] < 4:
        raise ValueError("ROI must be x,y,w,h with x,y >= 0 and w,h >= 4")
    return parts


class SimulatedLed:
    """In-memory LED driver for --simulate and unit tests (records exact state history)."""

    def __init__(self, pin, active_low=False):
        self.pin = pin
        self.active_low = active_low
        self.state = False
        self.transitions = []

    def set(self, on: bool):
        self.state = bool(on)
        self.transitions.append((local_clock(), self.state))

    def close(self):
        self.state = False

    def describe(self):
        return {"enabled": True, "gpio": self.pin, "backend": "simulated", "active_low": self.active_low}


class GpioLed:
    """Raspberry Pi GPIO LED driver supporting Pi 5 (RP1), Pi 3 A+, and Pi Zero 2 W."""

    def __init__(self, pin, active_low=False):
        self.pin = int(pin)
        self.active_low = bool(active_low)
        self.backend = None
        self._handle = None
        self._chip = None
        self._line = None
        self._device = None
        self._open()
        self.set(False)

    def _open(self):
        errors = []
        # 1. lgpio: native on Raspberry Pi OS Bookworm / Pi 5 (RP1) and older Pis.
        try:
            import lgpio
            for chip in (4, 0):
                try:
                    handle = lgpio.gpiochip_open(chip)
                except Exception as exc:
                    errors.append(f"lgpio chip {chip}: {exc}")
                    continue
                try:
                    lgpio.gpio_claim_output(handle, self.pin, int(self.active_low))
                except Exception as exc:
                    lgpio.gpiochip_close(handle)
                    errors.append(f"lgpio claim {chip}/{self.pin}: {exc}")
                    continue
                self.backend = f"lgpio (gpiochip{chip})"
                self._handle = (lgpio, handle)
                return
        except ImportError as exc:
            errors.append(f"lgpio: {exc}")

        # 2. gpiod (libgpiod v2 or v1).
        try:
            import gpiod
            for dev in ("/dev/gpiochip4", "/dev/gpiochip0"):
                if not Path(dev).exists():
                    continue
                try:
                    if hasattr(gpiod, "request_lines"):
                        val = gpiod.line.Value.ACTIVE if self.active_low else gpiod.line.Value.INACTIVE
                        req = gpiod.request_lines(
                            dev, consumer="gopro-node-led",
                            config={self.pin: gpiod.LineSettings(direction=gpiod.line.Direction.OUTPUT, output_value=val)},
                        )
                        self.backend = f"gpiod-v2 ({dev})"
                        self._line = (gpiod, req, "v2")
                        return
                    chip = gpiod.Chip(dev)
                    line = chip.get_line(self.pin)
                    line.request(consumer="gopro-node-led", type=gpiod.LINE_REQ_DIR_OUT,
                                 default_vals=[int(self.active_low)])
                    self.backend = f"gpiod-v1 ({dev})"
                    self._chip = chip
                    self._line = (gpiod, line, "v1")
                    return
                except Exception as exc:
                    errors.append(f"gpiod {dev}: {exc}")
        except ImportError as exc:
            errors.append(f"gpiod: {exc}")

        # 3. gpiozero fallback.
        try:
            from gpiozero import DigitalOutputDevice
            self._device = DigitalOutputDevice(self.pin, active_high=not self.active_low, initial_value=False)
            self.backend = "gpiozero"
            return
        except Exception as exc:
            errors.append(f"gpiozero: {exc}")

        raise RuntimeError("No usable Raspberry Pi GPIO backend (" + "; ".join(errors) + ")")

    def set(self, on: bool):
        level = int(not on) if self.active_low else int(bool(on))
        if self._handle is not None:
            lgpio, handle = self._handle
            lgpio.gpio_write(handle, self.pin, level)
        elif self._line is not None:
            gpiod, obj, ver = self._line
            if ver == "v2":
                obj.set_value(self.pin, gpiod.line.Value.ACTIVE if level else gpiod.line.Value.INACTIVE)
            else:
                obj.set_value(level)
        elif self._device is not None:
            if on:
                self._device.on()
            else:
                self._device.off()

    def close(self):
        try:
            self.set(False)
        except Exception:
            pass
        if self._handle is not None:
            lgpio, handle = self._handle
            self._handle = None
            try:
                lgpio.gpio_free(handle, self.pin)
            except Exception:
                pass
            try:
                lgpio.gpiochip_close(handle)
            except Exception:
                pass
        if self._line is not None:
            _, obj, _ = self._line
            self._line = None
            try:
                obj.release()
            except Exception:
                pass
        if self._chip is not None:
            try:
                self._chip.close()
            except Exception:
                pass
            self._chip = None
        if self._device is not None:
            try:
                self._device.close()
            except Exception:
                pass
            self._device = None

    def describe(self):
        return {"enabled": True, "gpio": self.pin, "backend": self.backend, "active_low": self.active_low}


def open_led(pin, active_low=False, simulate=False):
    """Open a Pi GPIO LED driver; gracefully degrades if GPIO is unavailable."""
    if pin is None:
        return None, {"enabled": False, "reason": "disabled"}
    if simulate:
        led = SimulatedLed(pin, active_low=active_low)
        return led, led.describe()
    try:
        led = GpioLed(pin, active_low=active_low)
        return led, led.describe()
    except Exception as exc:
        return None, {"enabled": False, "gpio": pin, "reason": str(exc)}


def safe_name(value):
    return re.sub(r"[^\w.-]+", "_", str(value)).strip("._") or "node"


def write_json(path, data):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(temporary, path)


class Conflict(RuntimeError):
    pass


class GoProUsbSource:
    """The GoPro attached to this Pi by USB, in webcam mode."""

    bind_ip = "0.0.0.0"  # survives the camera re-enumerating with another host address

    def __init__(self, port, resolution=12, fov=None, serial=None):
        self.port, self.resolution, self.fov, self.serial = port, resolution, fov, serial
        self.camera = None
        self.webcam = None

    def discover(self):
        from gopro_control import discover_usb_cameras
        cameras = discover_usb_cameras()
        if self.serial:
            cameras = [c for c in cameras if str(c.info.get("serial_number", "")).endswith(self.serial)]
        if not cameras:
            raise RuntimeError("No USB GoPro answered: check the cable, its power supply, and that it is on")
        self.camera = sorted(cameras, key=lambda c: str(c.info.get("serial_number", "")))[0]

    def start(self):
        self.webcam = self.camera.webcam_start_auto(port=self.port, resolution=self.resolution, fov=self.fov)
        return self.webcam

    def stop(self):
        if self.camera is not None:
            try:
                self.camera.webcam_stop()
            except Exception as exc:
                print(f"GoPro webcam stop failed: {exc}", flush=True)

    def restart(self):
        self.stop()
        time.sleep(1)
        self.discover()
        return self.start()

    def describe(self):
        if self.camera is None:
            return {"type": "gopro_usb", "connected": False}
        info = self.camera.info
        return {"type": "gopro_usb", "connected": True, "label": self.camera.label,
                "model": info.get("model_name"), "serial": info.get("serial_number"),
                "firmware": info.get("firmware_version"), "base_url": self.camera.base_url,
                "webcam": self.webcam}


class SimulatedSource:
    """Replay a saved MPEG-TS file to the node's UDP port in real time, looping."""

    bind_ip = "127.0.0.1"

    def __init__(self, path, port, datagram=1316):
        self.path, self.port, self.datagram = Path(path), port, datagram
        self.data = self.path.read_bytes()
        frames, _ = index_files([self.path])
        if len(frames) < 2:
            raise ValueError(f"{self.path}: no video frames found to replay")
        self.frames = frames
        self.thread = None
        self.halt = threading.Event()

    def discover(self):
        pass

    def start(self):
        self.halt = threading.Event()
        self.thread = threading.Thread(target=self._replay, args=(self.halt,), name="Replay", daemon=True)
        self.thread.start()
        return {"variant": "simulated", "file": self.path.name}

    def _replay(self, halt):
        out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            period = (self.frames[-1].pts - self.frames[0].pts) / PTS_HZ / (len(self.frames) - 1)
            while not halt.is_set():
                start = time.monotonic()
                offsets = [f.offset for f in self.frames[1:]] + [len(self.data)]
                sent = 0
                for frame, until in zip(self.frames, offsets):
                    delay = start + (frame.pts - self.frames[0].pts) / PTS_HZ - time.monotonic()
                    if delay > 0 and halt.wait(delay):
                        return
                    while sent < until:
                        out.sendto(self.data[sent:min(until, sent + self.datagram)], ("127.0.0.1", self.port))
                        sent += self.datagram
                    sent = until
                halt.wait(period)
        finally:
            out.close()

    def stop(self):
        self.halt.set()
        if self.thread is not None:
            self.thread.join()

    def restart(self):
        self.stop()
        return self.start()

    def describe(self):
        return {"type": "simulated", "connected": True, "label": f"simulated ({self.path.name})"}


class Recording:
    """Byte-exact stream segments plus one frames.csv row per started frame."""

    def __init__(self, root, node, session, slot, camera, segment_seconds, led_info=None, led_roi=None):
        base = safe_name(f"{session}_{node}")
        path, suffix = root / base, 1
        while path.exists():
            suffix += 1
            path = root / f"{base}_{suffix}"
        path.mkdir(parents=True)
        self.path, self.id = path, path.name
        self.segment_seconds = segment_seconds
        self.segment_index = 0
        self.segment_file = None
        self.segment_started = None
        self.frames = 0
        self.bytes = 0
        self.last_sync = 0.
        self.lock = threading.Lock()
        self.csv_file = (path / "frames.csv").open("w", newline="", encoding="utf-8")
        self.rows = csv.writer(self.csv_file)
        self.rows.writerow(FRAME_COLUMNS)
        self.meta = {
            "format": "gopro-node-recording", "version": VERSION, "node": node, "recording_id": self.id,
            "session": session, "slot": slot, "camera": camera, "clock": CLOCK_NOTE,
            "started_unix": time.time(), "started_clock": local_clock(), "stopped_unix": None,
            "stopped_clock": None, "complete": False, "segments": [], "frames": 0, "bytes": 0,
            "frames_csv": "frames.csv", "frame_columns": FRAME_COLUMNS, "pts_hz": PTS_HZ,
            "stream": "MPEG-TS bytes exactly as received; concatenate segments in order",
            "led": led_info or {"enabled": False},
            "led_roi": list(led_roi) if led_roi is not None else None,
            "led_flashes": [],
            "events": [],
        }
        self.save()

    def led_flash(self, burst, phase, node_clock, trigger="auto", gpio=None, uncertainty_s=0.0):
        with self.lock:
            self.meta["led_flashes"].append({
                "burst": burst, "phase": phase, "node_clock": float(node_clock),
                "trigger": str(trigger), "gpio": gpio, "uncertainty_s": round(float(uncertainty_s), 9),
                "unix": time.time(),
            })

    def save(self):
        with self.lock:
            self.meta["frames"], self.meta["bytes"] = self.frames, self.bytes
            write_json(self.path / "node.json", self.meta)

    def event(self, kind, detail=""):
        with self.lock:
            self.meta["events"].append({"event": kind, "detail": str(detail), "unix": time.time(),
                                        "clock": local_clock()})
        self.save()
        print(f"[{self.id}] {kind}: {detail}", flush=True)

    def _rotate(self, arrival):
        if self.segment_file is not None:
            self._sync()
            self.segment_file.close()
        self.segment_index += 1
        name = f"stream_{self.segment_index:04d}.ts"
        self.segment_file = (self.path / name).open("xb")
        self.segment_started = arrival
        with self.lock:
            self.meta["segments"].append({"file": name, "first_byte": self.bytes, "first_frame": self.frames})
        self.save()

    def write(self, data, frames, arrival):
        if self.segment_file is None or arrival - self.segment_started >= self.segment_seconds:
            self._rotate(arrival)
        self.segment_file.write(data)
        for frame in frames:
            self.rows.writerow([frame.index, frame.pts, f"{frame.arrival:.9f}", frame.offset,
                                self.segment_index, int(frame.keyframe)])
        self.bytes += len(data)
        self.frames += len(frames)
        if arrival - self.last_sync >= 1:
            self._sync()
            self.last_sync = arrival

    def _sync(self):
        # A battery-powered node can lose power at any time: keep at most ~1 s unsynced.
        for file in (self.segment_file, self.csv_file):
            if file is not None and not file.closed:
                file.flush()
                os.fsync(file.fileno())

    def close(self, stats, reason):
        try:
            if self.segment_file is not None:
                self._sync()
                self.segment_file.close()
        finally:
            self.csv_file.flush()
            os.fsync(self.csv_file.fileno())
            self.csv_file.close()
            with self.lock:
                for segment in self.meta["segments"]:
                    segment["bytes"] = (self.path / segment["file"]).stat().st_size
                self.meta.update({"stopped_unix": time.time(), "stopped_clock": local_clock(),
                                  "complete": True, "stop_reason": reason, "stream_stats": stats})
            self.save()
        return self.summary()

    def summary(self):
        with self.lock:
            return {key: self.meta[key] for key in ("recording_id", "session", "slot", "complete",
                                                   "started_unix", "stopped_unix")} | {
                "frames": self.frames, "bytes": self.bytes,
                "segments": len(self.meta["segments"]), "events": len(self.meta["events"])}


class Run:
    """Threads and state of one active recording."""

    def __init__(self, recording, sock, outlet, preview):
        self.recording, self.sock, self.outlet, self.preview = recording, sock, outlet, preview
        self.halt = threading.Event()
        self.queue = queue.SimpleQueue()
        self.indexer = TsIndexer()
        self.recent = deque(maxlen=300)
        self.last_data = local_clock()
        self.first_frame_at = None
        self.preview_errors = 0
        self.restarts = 0
        self.blink_lock = threading.Lock()
        self.led_bursts = 0
        self.last_blink_at = None
        self.last_blink_restarts = 0
        self.threads = []
        self.started = local_clock()


class Node:
    def __init__(self, name, data_dir, source, port, segment_minutes=30, stall_timeout=10,
                 max_hours=8, min_free_gb=2, led=None, led_info=None, led_interval=900.,
                 led_start_delay=3., led_roi=None, led_durations=LED_DURATIONS):
        self.name, self.data_dir, self.source, self.port = name, Path(data_dir), source, port
        self.segment_seconds = segment_minutes * 60
        self.stall_timeout, self.max_seconds, self.min_free = stall_timeout, max_hours * 3600, min_free_gb * 1e9
        self.led = led
        self.led_info = led_info or (led.describe() if led is not None else {"enabled": False})
        self.led_interval = float(led_interval)
        self.led_start_delay = float(led_start_delay)
        self.led_roi = list(led_roi) if led_roi is not None else None
        self.led_durations = tuple(float(d) for d in led_durations)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.run = None
        self.last_summary = None
        self.sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # Non-blocking preview forwarding ensures Wi-Fi TX congestion can never
        # stall _receive and add arrival jitter to recorded camera frames.
        self.sender.setblocking(False)

    def close(self):
        self.stop("node shutdown")
        if self.led is not None:
            self.led.close()
        try:
            self.sender.close()
        except OSError:
            pass

    def disk_free(self):
        return shutil.disk_usage(self.data_dir).free

    # -- control -------------------------------------------------------------
    def start(self, session, slot, preview_host=None, preview_port=None):
        if not session or not NAME_RE.match(safe_name(session)):
            raise ValueError("A session name is required")
        preview = (preview_host, int(preview_port)) if preview_host and preview_port else None
        with self.lock:
            if self.run is not None:
                if self.run.recording.meta["session"] != session:
                    raise Conflict(f"Already recording session {self.run.recording.meta['session']}")
                self.run.preview = preview  # same session: the laptop reconnected
                return self.status()
            if self.disk_free() < self.min_free:
                raise RuntimeError("Not enough free space on this node")
            self.source.discover()
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)
                sock.bind((self.source.bind_ip, self.port))
                sock.settimeout(.5)
                recording = Recording(self.data_dir, self.name, session, slot, self.source.describe(),
                                      self.segment_seconds, led_info=self.led_info, led_roi=self.led_roi)
            except BaseException:
                sock.close()
                raise
            run = Run(recording, sock, self._outlet(recording), preview)
            self.run = run
            # Receive before the camera starts so its first headers are kept.
            for target, label in ((self._receive, "Receive"), (self._write, "Write"), (self._monitor, "Monitor")):
                thread = threading.Thread(target=target, args=(run,), name=label, daemon=True)
                run.threads.append(thread)
                thread.start()
            try:
                webcam = self.source.start()
            except BaseException as exc:
                recording.event("camera_start_failed", exc)
                self._finish(run, "camera start failed")
                raise
            recording.meta["camera"] = self.source.describe() | {"webcam": webcam}
            recording.event("recording_started", f"slot {slot}; preview {preview}")
            return self.status()

    def _outlet(self, recording):
        if StreamInfo is None:
            recording.event("lsl_unavailable", LSL_ERROR)
            return None
        info = StreamInfo(f"GoProNode_{self.name}_Frames", "VideoFrameClock", 2, 0, "double64",
                          f"gopro-node-{self.name}-{recording.id}")
        desc = info.desc()
        for key in ("node", "recording_id", "session", "slot"):
            desc.append_child_value(key, str(recording.meta[key]))
        desc.append_child_value("timestamp_policy", "Arrival on node clock; camera PTS in channel 2")
        channels = desc.append_child("channels")
        for label, unit in (("frame_index", "count"), ("camera_pts_seconds", "s")):
            channel = channels.append_child("channel")
            channel.append_child_value("label", label)
            channel.append_child_value("unit", unit)
        return StreamOutlet(info)

    def stop(self, reason="requested"):
        with self.lock:
            run, self.run = self.run, None
        if run is None:
            return self.last_summary
        return self._finish(run, reason)

    def _finish(self, run, reason):
        with self.lock:
            if self.run is run:
                self.run = None
        run.halt.set()
        self.source.stop()
        current = threading.current_thread()
        for thread in run.threads:
            if thread is not current and thread.name != "Write":
                thread.join()
        run.queue.put(None)
        for thread in run.threads:
            if thread is not current and thread.name == "Write":
                thread.join()
        run.sock.close()
        if self.led is not None:
            try:
                self.led.set(False)
            except Exception:
                pass
        stats = run.indexer.stats() | {"preview_errors": run.preview_errors, "camera_restarts": run.restarts,
                                       "led_bursts": run.led_bursts}
        summary = run.recording.close(stats, reason)
        run.outlet = None
        self.last_summary = summary
        print(f"[{summary['recording_id']}] stopped ({reason}): {summary['frames']} frames, "
              f"{summary['bytes']/1e9:.2f} GB", flush=True)
        return summary

    def blink(self, trigger="manual"):
        """Emit one coded 3-pulse GPIO LED burst stamped directly on this node's clock."""
        if self.led is None:
            raise RuntimeError(f"LED sync is not enabled on node {self.name}: {self.led_info.get('reason', 'disabled')}")
        with self.lock:
            run = self.run
        if run is None:
            raise Conflict("Node is not currently recording")
        return self._run_blink(run, trigger)

    def _run_blink(self, run, trigger):
        if self.led is None or run.halt.is_set():
            return None
        with run.blink_lock:
            if run.halt.is_set():
                return None
            burst = f"{self.name}_{run.led_bursts + 1}_{int(time.time() * 1000)}"
            gpio = self.led_info.get("gpio")
            try:
                # Ensure dark baseline before ON_1.
                self.led.set(False)
                run.recording.led_flash(burst, "BEGIN", local_clock(), trigger=trigger, gpio=gpio)
                if run.halt.wait(0.25):
                    run.recording.led_flash(burst, "CANCELLED", local_clock(), trigger=trigger, gpio=gpio)
                    return None
                for step, duration in enumerate(self.led_durations):
                    white = step % 2 == 0
                    phase = f"{'ON' if white else 'OFF'}_{step // 2 + 1}"
                    before = local_clock()
                    self.led.set(white)
                    after = local_clock()
                    run.recording.led_flash(
                        burst, phase, 0.5 * (before + after),
                        trigger=trigger, gpio=gpio, uncertainty_s=0.5 * (after - before),
                    )
                    if run.halt.wait(duration):
                        self.led.set(False)
                        run.recording.led_flash(burst, "CANCELLED", local_clock(), trigger=trigger, gpio=gpio)
                        return None
                self.led.set(False)
                finished = local_clock()
                run.recording.led_flash(burst, "END", finished, trigger=trigger, gpio=gpio)
                run.led_bursts += 1
                run.last_blink_at = finished
                run.last_blink_restarts = run.restarts
                run.recording.event("led_sync_burst", f"{burst} ({trigger})")
                return {"burst": burst, "trigger": trigger, "node": self.name, "node_clock": finished, "gpio": gpio}
            finally:
                try:
                    self.led.set(False)
                except Exception:
                    pass
                run.recording.save()

    # -- threads -------------------------------------------------------------
    def _receive(self, run):
        buffer = bytearray(65536)
        backoff, next_restart = 5., 0.
        while not run.halt.is_set():
            try:
                size = run.sock.recv_into(buffer)
            except socket.timeout:
                now = local_clock()
                if now - run.last_data > self.stall_timeout and now >= next_restart:
                    run.recording.event("stall", f"no video for {now - run.last_data:.0f} s; restarting webcam")
                    try:
                        self.source.restart()
                        run.restarts += 1
                    except Exception as exc:
                        run.recording.event("restart_failed", exc)
                    next_restart, backoff = now + backoff, min(backoff * 2, 60)
                continue
            except OSError:
                if run.halt.is_set():
                    break
                raise
            arrival = local_clock()
            data = bytes(buffer[:size])
            frames = run.indexer.feed(data, arrival)
            run.queue.put((data, frames, arrival))
            preview = run.preview
            if preview is not None:
                try:
                    self.sender.sendto(data, preview)
                except OSError:
                    run.preview_errors += 1
            if frames:
                if run.first_frame_at is None:
                    run.first_frame_at = arrival
                run.recent.extend(f.arrival for f in frames)
                if run.outlet is not None:
                    for frame in frames:
                        run.outlet.push_sample([float(frame.index), frame.pts / PTS_HZ], frame.arrival)
            run.last_data = arrival
            backoff = 5.

    def _write(self, run):
        while (item := run.queue.get()) is not None:
            try:
                run.recording.write(*item)
            except Exception as exc:
                run.recording.event("write_failed", exc)
                threading.Thread(target=self.stop, args=("storage error",), daemon=True).start()
                # Keep draining so the receiver never blocks; nothing more can be saved.
                while run.queue.get() is not None:
                    pass
                return

    def _monitor(self, run):
        next_save = local_clock() + 5.0
        while not run.halt.wait(0.5):
            now = local_clock()
            if self.led is not None and run.first_frame_at is not None:
                trigger = None
                if run.last_blink_at is None and now - run.first_frame_at >= self.led_start_delay:
                    trigger = "start"
                elif (run.restarts > run.last_blink_restarts
                      and now - run.last_data < 1.0
                      and (run.last_blink_at is None or now - run.last_blink_at >= self.led_start_delay)):
                    trigger = "restart"
                elif (self.led_interval > 0 and run.last_blink_at is not None
                      and now - run.last_blink_at >= self.led_interval):
                    trigger = "periodic"
                if trigger is not None:
                    try:
                        self._run_blink(run, trigger)
                    except Exception as exc:
                        run.recording.event("led_blink_failed", exc)
            if now >= next_save:
                run.recording.save()
                next_save = now + 5.0
                reason = None
                if self.disk_free() < self.min_free:
                    reason = "storage almost full"
                elif now - run.started > self.max_seconds:
                    reason = "maximum recording length reached"
                if reason:
                    run.recording.event("auto_stop", reason)
                    threading.Thread(target=self.stop, args=(reason,), daemon=True).start()
                    return

    # -- reporting -----------------------------------------------------------
    def status(self):
        with self.lock:
            run = self.run
        status = {"node": self.name, "version": VERSION, "state": "recording" if run else "idle",
                  "clock": local_clock(), "lsl": LSL_ERROR is None, "lsl_error": LSL_ERROR,
                  "led": self.led_info, "led_roi": self.led_roi,
                  "disk_free_gb": round(self.disk_free() / 1e9, 2), "camera": self.source.describe(),
                  "last_recording": self.last_summary}
        if run is not None:
            now = local_clock()
            window = min(5., now - run.started)
            recent = [t for t in tuple(run.recent) if now - t <= window]  # tuple(): atomic copy
            status["recording"] = run.recording.summary() | {
                "elapsed_s": round(now - run.started, 1), "fps": round(len(recent) / window, 1) if window > 0 else 0.,
                "last_data_age_s": round(now - run.last_data, 2), "stream": run.indexer.stats(),
                "preview": list(run.preview) if run.preview else None, "preview_errors": run.preview_errors,
                "camera_restarts": run.restarts, "led_bursts": run.led_bursts}
        return status

    def recordings(self):
        with self.lock:
            active = self.run.recording.id if self.run else None
        result = []
        for path in sorted(p for p in self.data_dir.iterdir() if p.is_dir()):
            try:
                meta = json.loads((path / "node.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            files = [{"name": f.name, "bytes": f.stat().st_size} for f in sorted(path.iterdir())
                     if f.is_file() and not f.name.endswith(".tmp")]
            result.append({"id": path.name, "active": path.name == active, "complete": meta.get("complete", False),
                           "session": meta.get("session"), "slot": meta.get("slot"), "frames": meta.get("frames"),
                           "files": files})
        return result

    def file_path(self, recording_id, filename):
        if not NAME_RE.match(recording_id) or not NAME_RE.match(filename):
            raise FileNotFoundError(filename)
        path = (self.data_dir / recording_id / filename).resolve()
        if not path.is_relative_to(self.data_dir.resolve()) or not path.is_file():
            raise FileNotFoundError(filename)
        return path


class Handler(BaseHTTPRequestHandler):
    server_version = f"GoProNode/{VERSION}"
    node: Node = None

    def log_message(self, fmt, *args):
        if not self.path.startswith(("/clock", "/status")):
            super().log_message(fmt, *args)

    def _json(self, code, data):
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        parts = [unquote(p) for p in url.path.split("/") if p]
        try:
            if parts == ["clock"]:
                return self._json(200, {"clock": local_clock()})
            if parts == ["status"]:
                return self._json(200, self.node.status())
            if parts == ["recordings"]:
                return self._json(200, self.node.recordings())
            if len(parts) == 3 and parts[0] == "recordings":
                return self._download(self.node.file_path(parts[1], parts[2]))
            return self._json(404, {"error": "not found"})
        except FileNotFoundError:
            return self._json(404, {"error": "no such file"})

    def do_POST(self):
        url = urlparse(self.path)
        query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        try:
            if url.path == "/start":
                host = query.get("preview_host") or self.client_address[0]
                return self._json(200, self.node.start(query.get("session"), query.get("slot", ""),
                                                       host, query.get("preview_port")))
            if url.path == "/blink":
                return self._json(200, {"blink": self.node.blink(query.get("reason", "manual"))})
            if url.path == "/stop":
                return self._json(200, {"stopped": self.node.stop() or None})
            return self._json(404, {"error": "not found"})
        except Conflict as exc:
            return self._json(409, {"error": str(exc)})
        except Exception as exc:
            return self._json(500, {"error": str(exc)})

    def _download(self, path):
        size = path.stat().st_size
        start, end = 0, size - 1
        header = self.headers.get("Range")
        if header:
            match = re.fullmatch(r"bytes=(\d+)-(\d*)", header.strip())
            if not match or int(match[1]) >= max(size, 1):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            start = int(match[1])
            end = min(int(match[2]), size - 1) if match[2] else size - 1
        self.send_response(206 if header else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        if header:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with path.open("rb") as file:
            file.seek(start)
            remaining = end - start + 1
            while remaining > 0 and (block := file.read(min(1 << 20, remaining))):
                self.wfile.write(block)
                remaining -= len(block)


class ClockEchoServer:
    """Lightweight UDP clock echo alongside HTTP for sub-ms RTT offset probes.

    Protocol: client sends an 8-byte nonce; node replies immediately with
    `nonce + <d local_clock()` (16 bytes), avoiding TCP/HTTP/JSON overhead.
    """

    def __init__(self, host, port):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((host, port))
        self.sock.settimeout(0.25)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, name="ClockEcho", daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(64)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(data) == 8:
                try:
                    self.sock.sendto(data + struct.pack("<d", local_clock()), addr)
                except OSError:
                    pass

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.0)


def make_server(node, host="0.0.0.0", port=8000):
    handler = type("NodeHandler", (Handler,), {"node": node})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    actual_port = server.server_address[1]
    try:
        echo = ClockEchoServer(host, actual_port)
    except OSError:
        echo = None
    server.clock_echo = echo
    original_close = server.server_close

    def close_all():
        if echo is not None:
            echo.close()
        original_close()

    server.server_close = close_all
    return server


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--name", default=socket.gethostname(), help="node name shown on the laptop (default: hostname)")
    parser.add_argument("--data-dir", type=Path, default=Path.home() / "gopro_node_recordings")
    parser.add_argument("--http-port", type=int, default=8000)
    parser.add_argument("--camera-port", type=int, default=8554, help="UDP port the GoPro streams to")
    parser.add_argument("--resolution", type=int, default=12, help="GoPro webcam resolution code: 12 = 1080p, 7 = 720p")
    parser.add_argument("--fov", type=int, help="GoPro webcam field-of-view code")
    parser.add_argument("--serial", help="use the USB GoPro whose serial number ends with this")
    parser.add_argument("--segment-minutes", type=float, default=30)
    parser.add_argument("--stall-timeout", type=float, default=10, help="restart webcam mode after this many silent seconds")
    parser.add_argument("--max-hours", type=float, default=8, help="stop automatically after this long")
    parser.add_argument("--min-free-gb", type=float, default=2, help="stop before the card is completely full")
    parser.add_argument("--led-gpio", type=int, default=DEFAULT_LED_GPIO,
                        help=f"BCM GPIO pin driving this node's sync LED (default: {DEFAULT_LED_GPIO})")
    parser.add_argument("--no-led", action="store_true", help="disable the per-node GPIO sync LED")
    parser.add_argument("--led-active-low", action="store_true", help="invert LED GPIO polarity (common-anode wiring)")
    parser.add_argument("--led-interval", type=float, default=900,
                        help="seconds between automatic periodic LED sync bursts (default: 900 = 15 min; 0 disables)")
    parser.add_argument("--led-start-delay", type=float, default=3.0,
                        help="seconds after first frames (or camera restart) before auto-blinking the LED")
    parser.add_argument("--led-roi", help="optional fixed corner LED box in pixels: x,y,w,h")
    parser.add_argument("--simulate", type=Path, help="replay this MPEG-TS file instead of using a camera")
    args = parser.parse_args(argv)
    if not NAME_RE.match(args.name):
        parser.error("--name may contain only letters, digits, '.', '-' and '_'")
    if args.led_interval < 0 or args.led_start_delay < 0:
        parser.error("--led-interval and --led-start-delay must be nonnegative")
    try:
        args.led_roi = parse_roi(args.led_roi)
    except ValueError as exc:
        parser.error(f"--led-roi: {exc}")
    return args


def main(argv=None):
    args = parse_args(argv)
    source = (SimulatedSource(args.simulate, args.camera_port) if args.simulate else
              GoProUsbSource(args.camera_port, args.resolution, args.fov, args.serial))
    pin = None if args.no_led else args.led_gpio
    led, led_info = open_led(pin, active_low=args.led_active_low, simulate=bool(args.simulate))
    node = Node(args.name, args.data_dir, source, args.camera_port, args.segment_minutes,
                args.stall_timeout, args.max_hours, args.min_free_gb,
                led=led, led_info=led_info, led_interval=args.led_interval,
                led_start_delay=args.led_start_delay, led_roi=args.led_roi)
    server = make_server(node, port=args.http_port)
    finished = threading.Event()

    def shutdown(*_):
        if not finished.is_set():
            finished.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    led_msg = (f"LED sync on GPIO {led_info['gpio']} ({led_info['backend']})"
               if led_info.get("enabled") else f"LED sync off ({led_info.get('reason', 'disabled')})")
    print(f"GoPro node '{args.name}' listening on port {args.http_port}; recordings in {args.data_dir}; {led_msg}"
          + ("" if LSL_ERROR is None else f"\nLSL unavailable ({LSL_ERROR}); recording still works"), flush=True)
    try:
        server.serve_forever()
    finally:
        node.close()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
