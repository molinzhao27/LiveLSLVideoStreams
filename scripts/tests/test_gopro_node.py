import csv
import gc
import json
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from gopro_node import Node, SimulatedSource, make_server
from tests.ts_helpers import free_port, make_ts
from ts_frames import index_files


class GoProNodeTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        clip = make_ts(self.root / "clip.ts", frames=60)
        self.source = SimulatedSource(clip, free_port())
        self.node = Node("bench", self.root / "data", self.source, self.source.port,
                         segment_minutes=1 / 60, stall_timeout=.6, min_free_gb=0)
        self.server = make_server(self.node, "127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.preview = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.preview.bind(("127.0.0.1", 0))
        self.preview.settimeout(.1)

    def tearDown(self):
        self.node.stop("test teardown")
        self.server.shutdown()
        self.server.server_close()
        self.preview.close()
        self.folder.cleanup()
        gc.collect()  # release node LSL outlets here, not during a later timing-sensitive test

    def call(self, method, path, headers=None):
        request = urllib.request.Request(self.base + path, method=method, headers=headers or {})
        with urllib.request.urlopen(request, timeout=10) as response:
            body = response.read()
            return response.status, response.headers, body

    def json(self, method, path):
        return json.loads(self.call(method, path)[1 + 1])

    def start(self, session="s1"):
        port = self.preview.getsockname()[1]
        return self.json("POST", f"/start?session={session}&slot=GoPro_1&preview_port={port}&preview_host=127.0.0.1")

    def drain_preview(self, seconds):
        received, deadline = 0, time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                received += len(self.preview.recv(65536))
            except socket.timeout:
                pass
        return received

    def test_records_exact_segments_frame_log_and_forwards_preview(self):
        status = self.start()
        self.assertEqual(status["state"], "recording")
        self.assertGreater(self.drain_preview(2.6), 0)
        live = self.json("GET", "/status")["recording"]
        self.assertGreater(live["fps"], 20)
        summary = self.json("POST", "/stop")["stopped"]
        folder = self.root / "data" / summary["recording_id"]
        meta = json.loads((folder / "node.json").read_text())
        self.assertTrue(meta["complete"])
        self.assertGreaterEqual(len(meta["segments"]), 2)  # rotated every second
        segments = [folder / s["file"] for s in meta["segments"]]
        self.assertEqual(sum(p.stat().st_size for p in segments), summary["bytes"])
        frames, _ = index_files(segments)
        with (folder / "frames.csv").open(newline="") as file:
            rows = list(csv.DictReader(file))
        self.assertEqual(len(rows), summary["frames"])
        self.assertEqual([int(r["pts_ticks"]) for r in rows], [f.pts for f in frames])
        arrivals = [float(r["arrival_node_clock"]) for r in rows]
        self.assertEqual(arrivals, sorted(arrivals))

    def test_second_session_is_refused_and_same_session_is_idempotent(self):
        self.start("s1")
        self.assertEqual(self.start("s1")["state"], "recording")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.start("other")
        self.assertEqual(caught.exception.code, 409)
        self.json("POST", "/stop")
        self.assertIsNone(self.node.run)
        # Stopping twice reports the finished recording again.
        self.assertTrue(self.json("POST", "/stop")["stopped"]["complete"])

    def test_listing_and_resumable_download(self):
        self.start()
        self.drain_preview(1.2)
        summary = self.json("POST", "/stop")["stopped"]
        listing = self.json("GET", "/recordings")
        entry = next(r for r in listing if r["id"] == summary["recording_id"])
        self.assertTrue(entry["complete"])
        original = (self.root / "data" / entry["id"] / "stream_0001.ts").read_bytes()
        status, headers, body = self.call("GET", f"/recordings/{entry['id']}/stream_0001.ts",
                                          {"Range": "bytes=1000-"})
        self.assertEqual(status, 206)
        self.assertEqual(body, original[1000:])
        self.assertEqual(headers["Content-Range"], f"bytes 1000-{len(original)-1}/{len(original)}")
        for bad in ("..%2F..%2Fetc", entry["id"] + "/..%2Fnode.json", entry["id"] + "/missing.ts"):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.call("GET", f"/recordings/{bad}")
            self.assertEqual(caught.exception.code, 404)

    def test_silent_camera_is_restarted_and_logged(self):
        self.start()
        self.drain_preview(.8)
        self.source.halt.set()  # camera goes quiet without the node asking
        self.drain_preview(2.5)
        summary = self.json("POST", "/stop")["stopped"]
        meta = json.loads((self.root / "data" / summary["recording_id"] / "node.json").read_text())
        self.assertIn("stall", [e["event"] for e in meta["events"]])
        self.assertGreaterEqual(meta["stream_stats"]["camera_restarts"], 1)

    def test_clock_endpoint_reports_node_clock(self):
        from gopro_node import local_clock
        from node_client import NodeClient, measure_offset
        before = local_clock()
        value = self.json("GET", "/clock")["clock"]
        self.assertGreaterEqual(value, before)
        self.assertLessEqual(value, local_clock())
        client = NodeClient("127.0.0.1", self.server.server_address[1])
        offset, trip, _ = measure_offset(client, local_clock)
        self.assertLess(abs(offset), 0.05)
        self.assertLess(trip, 0.1)
        # Falls back cleanly to HTTP when UDP echo is closed.
        self.server.clock_echo.close()
        offset_http, trip_http, _ = measure_offset(client, local_clock, count=3)
        self.assertLess(abs(offset_http), 0.05)
        self.assertLess(trip_http, 0.2)

    def test_per_node_led_auto_blinks_on_start_and_manual_endpoint(self):
        from gopro_node import SimulatedLed
        led = SimulatedLed(pin=17)
        self.node.led = led
        self.node.led_info = led.describe()
        self.node.led_start_delay = 0.05
        self.node.led_interval = 0.0
        self.node.led_durations = (0.03, 0.03, 0.04, 0.03, 0.05, 0.03)
        self.node.led_roi = [4, 4, 16, 16]
        status = self.start()
        self.assertTrue(status["led"]["enabled"])
        self.assertEqual(status["led"]["gpio"], 17)
        # Wait for automatic start LED burst to complete.
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            self.drain_preview(0.15)
            live = self.json("GET", "/status")["recording"]
            if live.get("led_bursts", 0) >= 1:
                break
        self.assertGreaterEqual(self.json("GET", "/status")["recording"]["led_bursts"], 1)
        # Trigger an explicit manual burst over HTTP POST /blink.
        reply = self.json("POST", "/blink?reason=manual_check")["blink"]
        self.assertEqual(reply["trigger"], "manual_check")
        self.assertEqual(reply["gpio"], 17)
        summary = self.json("POST", "/stop")["stopped"]
        self.assertFalse(led.state)  # LED always left OFF after stop
        meta = json.loads((self.root / "data" / summary["recording_id"] / "node.json").read_text())
        self.assertEqual(meta["led_roi"], [4, 4, 16, 16])
        self.assertEqual(meta["stream_stats"]["led_bursts"], 2)
        triggers = {e["trigger"] for e in meta["led_flashes"]}
        self.assertEqual(triggers, {"start", "manual_check"})
        # Each burst has all 6 ON/OFF edges.
        bursts = list(dict.fromkeys(e["burst"] for e in meta["led_flashes"]))
        self.assertEqual(len(bursts), 2)
        for bid in bursts:
            phases = [e["phase"] for e in meta["led_flashes"] if e["burst"] == bid]
            self.assertEqual(phases, ["BEGIN", "ON_1", "OFF_1", "ON_2", "OFF_2", "ON_3", "OFF_3", "END"])


if __name__ == "__main__":
    unittest.main()
