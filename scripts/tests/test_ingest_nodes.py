import csv
import gc
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np
from ingest_nodes import ingest_session
from ts_frames import index_files
from xdf_writer import XdfWriter

from tests.ts_helpers import free_port, make_ts

OFFSET, DRIFT, LATENCY = 1000., 50e-6, .2


def laptop_minus_node(node_time):
    return OFFSET + DRIFT * node_time


def node_recording(folder, clips, recording_id="session_n1", seed=0):
    """Segments + frame log as the node writes them; returns ideal node times by stream order."""
    folder.mkdir(parents=True)
    data = b"".join(Path(c).read_bytes() for c in clips)
    cut = len(data) // 2 // 188 * 188 + 3 * 188
    (folder / "stream_0001.ts").write_bytes(data[:cut])
    (folder / "stream_0002.ts").write_bytes(data[cut:])
    frames, stats = index_files([folder / "stream_0001.ts", folder / "stream_0002.ts"])
    rng = np.random.default_rng(seed)
    ends = np.cumsum([Path(c).stat().st_size for c in clips])
    ideal, rows, start, clip, first = [], [], 10., 0, None
    for k, frame in enumerate(frames):
        while frame.offset >= ends[clip]:
            clip, start, first = clip + 1, ideal[-1] + 1., None
        first = frame.pts if first is None else first
        # Decode order arrival: frames leave the camera one period apart.
        position = sum(1 for f in frames[:k] if f.offset >= (ends[clip - 1] if clip else 0))
        when = start + position / 30 + LATENCY
        ideal.append(when)
        jitter = 0. if k % 7 == 0 else abs(rng.normal(0, .004))
        rows.append([k, frame.pts, f"{when + jitter:.9f}", frame.offset, 1 + (frame.offset >= cut), int(frame.keyframe)])
    with (folder / "frames.csv").open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["frame_index", "pts_ticks", "arrival_node_clock", "byte_offset", "segment", "keyframe"])
        writer.writerows(rows)
        file.write("999,12")  # a row cut off by power loss
    (folder / "node.json").write_text(json.dumps({
        "recording_id": recording_id, "complete": True, "camera": {"label": "simulated"}, "stream_stats": stats,
        "segments": [{"file": "stream_0001.ts"}, {"file": "stream_0002.ts"}]}))
    return frames, np.asarray(ideal)


def session(root, recording_id, clock, span):
    raw = root / "raw"
    raw.mkdir(parents=True)
    manifest = {"finished": "test", "videos": [], "gopro_recordings": [], "gopro_nodes": [
        {"slot": "GoPro_1", "node": "n1", "address": "127.0.0.1", "recording_id": recording_id}]}
    node_times = np.arange(span[0] - 5, span[1] + 5, 2.)
    with XdfWriter(raw / "streams.xdf") as writer:
        def header(name, kind, source):
            return (f"<info><name>{name}</name><type>{kind}</type><channel_count>2</channel_count>"
                    f"<nominal_srate>0</nominal_srate><channel_format>double64</channel_format>"
                    f"<source_id>{source}</source_id></info>")
        if clock == "pings":
            sid = writer.add_stream(header("GoPro_1_NodeClock", "ClockOffset", "local"), "double64", 2)
            writer.write_clock_offset(sid, 0, 0)
            laptop = node_times + laptop_minus_node(node_times)
            writer.write_samples(sid, laptop, np.column_stack([laptop_minus_node(node_times), np.full(len(laptop), .002)]))
        elif clock == "lsl":
            sid = writer.add_stream(header("GoProNode_n1_Frames", "VideoFrameClock", f"gopro-node-n1-{recording_id}"),
                                    "double64", 2)
            for t in node_times:
                writer.write_clock_offset(sid, t + laptop_minus_node(t), laptop_minus_node(t))
            writer.write_samples(sid, node_times, np.zeros((len(node_times), 2)))
    (raw / "session.json").write_text(json.dumps(manifest))
    return root


def frame_table(root, video):
    with (root / "raw" / video["frame_times"]).open(newline="") as file:
        return list(csv.DictReader(file))


class IngestNodesTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)

    def tearDown(self):
        self.folder.cleanup()

    def test_camera_restart_and_jitter_map_to_laptop_clock_within_a_millisecond(self):
        clips = [make_ts(self.root / "a.ts", frames=60), make_ts(self.root / "b.ts", frames=45)]
        frames, ideal = node_recording(self.root / "sd" / "session_n1", clips)
        root = session(self.root / "session", "session_n1", "pings", (ideal[0], ideal[-1]))
        results, failures = ingest_session(root, from_dir=self.root / "sd", export=False)
        self.assertEqual(failures, [])
        video = results[0]
        self.assertEqual(video["frames"], len(frames))
        self.assertEqual(video["timing"]["timing_segments"], 2)
        self.assertEqual(video["timing"]["discontinuities"], 1)
        self.assertTrue(video["timing"]["clock_source"].startswith("Laptop HTTP"))
        stamps = np.array([float(r["lsl_timestamp"]) for r in frame_table(root, video)])
        expected = ideal + laptop_minus_node(ideal)
        self.assertLess(np.abs(stamps - expected).max(), .001)
        capture = cv2.VideoCapture(str(root / "raw" / video["file"]))
        self.assertEqual(int(capture.get(cv2.CAP_PROP_FRAME_COUNT)), len(frames))
        capture.release()
        manifest = json.loads((root / "raw" / "session.json").read_text())
        self.assertEqual([v["file"] for v in manifest["videos"]], ["GoPro_1_n1.mp4"])
        self.assertFalse(manifest["videos"][0]["frame_clock_in_xdf"])
        # Running again does not duplicate the camera.
        self.assertEqual(ingest_session(root, from_dir=self.root / "sd", export=False), ([], []))

    def test_reordered_frames_use_lsl_offsets_and_keep_camera_spacing(self):
        clip = make_ts(self.root / "b.ts", frames=60, bframes=True)
        _frames, ideal = node_recording(self.root / "sd" / "session_n1", [clip])
        root = session(self.root / "session", "session_n1", "lsl", (ideal[0], ideal[-1]))
        results, failures = ingest_session(root, from_dir=self.root / "sd", export=False, verify=True)
        self.assertEqual(failures, [])
        video = results[0]
        self.assertTrue(video["timing"]["clock_source"].startswith("LSL"))
        stamps = np.array([float(r["lsl_timestamp"]) for r in frame_table(root, video)])
        spacing = np.diff(stamps)
        self.assertTrue(np.all(np.abs(spacing - 1 / 30) < 1e-4))
        # Presentation order follows the camera clock even though frames arrived reordered.
        pts = np.array([float(r["camera_pts_seconds"]) for r in frame_table(root, video)])
        self.assertTrue(np.all(np.diff(pts) > 0))

    def test_missing_clock_measurements_fail_without_publishing_files(self):
        clip = make_ts(self.root / "a.ts", frames=30)
        _, ideal = node_recording(self.root / "sd" / "session_n1", [clip])
        root = session(self.root / "session", "session_n1", "none", (ideal[0], ideal[-1]))
        results, failures = ingest_session(root, from_dir=self.root / "sd", export=False)
        self.assertEqual(results, [])
        self.assertIn("no node clock measurements", failures[0]["error"])
        manifest = json.loads((root / "raw" / "session.json").read_text())
        self.assertEqual(manifest["videos"], [])
        self.assertEqual(len(manifest["node_ingest_failures"]), 1)
        self.assertFalse((root / "raw" / "GoPro_1_n1.mp4").exists())

    def test_long_segment_envelope_rejects_multi_second_usb_buffering_surge(self):
        from ingest_nodes import node_times
        from ts_frames import PTS_HZ
        rng = np.random.default_rng(3)
        n = 3600  # 120 s at 30 fps
        ticks = np.arange(n, dtype=np.int64) * (PTS_HZ // 30)
        true_sec = ticks / PTS_HZ
        true_node = 50.0 + true_sec * (1.0 + 20e-6)  # 20 ppm GoPro-to-Pi drift
        arrival = true_node + np.abs(rng.normal(0, 0.002, n))
        # Ensure at least one low-jitter packet per 15 s block, plus a 10 s +25 ms USB surge.
        arrival[::20] = true_node[::20]
        arrival[1500:1800] += 0.025
        mapped, _ = node_times(ticks, arrival)
        self.assertLess(np.abs(mapped - true_node).max(), 0.002)

    def test_standard_sender_clock_lsl_offsets_and_spikes_map_cleanly(self):
        clip = make_ts(self.root / "c.ts", frames=60)
        _frames, ideal = node_recording(self.root / "sd" / "session_n1", [clip])
        root = self.root / "std_session"
        raw = root / "raw"
        raw.mkdir(parents=True)
        manifest = {"finished": "test", "videos": [], "gopro_recordings": [], "gopro_nodes": [
            {"slot": "GoPro_1", "node": "n1", "address": "127.0.0.1", "recording_id": "session_n1"}]}
        nt = np.arange(ideal[0] - 5, ideal[-1] + 5, 2.0)
        offsets = laptop_minus_node(nt)
        offsets[len(offsets) // 2] += 0.05  # Wi-Fi spike
        with XdfWriter(raw / "streams.xdf") as writer:
            header = ("<info><name>GoProNode_n1_Frames</name><type>VideoFrameClock</type><channel_count>2</channel_count>"
                      "<nominal_srate>0</nominal_srate><channel_format>double64</channel_format>"
                      "<source_id>gopro-node-n1-session_n1</source_id></info>")
            sid = writer.add_stream(header, "double64", 2)
            for t, off in zip(nt, offsets):
                # Standard XDF convention: collection_time is on sender/node clock `t`.
                writer.write_clock_offset(sid, t, off)
            writer.write_samples(sid, nt, np.zeros((len(nt), 2)))
        (raw / "session.json").write_text(json.dumps(manifest))
        results, failures = ingest_session(root, from_dir=self.root / "sd", export=False)
        self.assertEqual(failures, [])
        rows = frame_table(root, results[0])
        stamps = np.array([float(r["lsl_timestamp"]) for r in rows])
        expected = ideal + laptop_minus_node(ideal)
        self.assertLess(np.abs(stamps - expected).max(), 0.001)
        arrivals = np.array([float(r["arrival_lsl_timestamp"]) for r in rows])
        self.assertTrue(np.isfinite(arrivals).all())

    def test_per_node_led_ingest_calibrates_and_exports_without_screen_flash(self):
        import av
        import pyxdf
        # Build a 12 s (360-frame) MPEG-TS clip with a tiny 14x14 red LED dot in the top-left corner
        # blinking in two distinct bursts (exposure delay 0.20 s on node clock).
        fps, n_frames = 30, 360
        ts_path = self.root / "led_clip.ts"
        start_node = 10.0
        exposure_delay = 0.20  # camera arrival is 200 ms after photon emission
        burst1_on = [11.0, 11.42, 11.90]
        burst1_off = [11.18, 11.72, 12.14]
        burst2_on = [17.0, 17.42, 17.90]
        burst2_off = [17.18, 17.72, 18.14]
        with av.open(str(ts_path), "w", format="mpegts") as container:
            codec = "libx264" if "libx264" in av.codecs_available else "mpeg4"
            opts = {"g": "15", "bf": "0"} | ({"preset": "ultrafast", "tune": "zerolatency"} if codec == "libx264" else {})
            stream = container.add_stream(codec, rate=fps, options=opts)
            stream.width, stream.height, stream.pix_fmt = 320, 180, "yuv420p"
            for i in range(n_frames):
                # Node arrival time of frame i is start_node + i/fps + exposure_delay,
                # so its true photon exposure time on the node clock is start_node + i/fps.
                t_exp = start_node + i / fps
                level = 20.0
                for ons, offs in ((burst1_on, burst1_off), (burst2_on, burst2_off)):
                    for on_t, off_t in zip(ons, offs):
                        level += 230.0 * float(np.clip((t_exp - on_t) * fps + 0.5, 0, 1)
                                               * np.clip((off_t - t_exp) * fps + 0.5, 0, 1))
                img = np.full((180, 320, 3), 30, dtype=np.uint8)
                # Tiny red LED dot (14x14 px) in top-left corner (RGB: R high, G/B low).
                img[6:20, 6:20, 0] = int(round(np.clip(level, 0, 255)))
                img[6:20, 6:20, 1] = 20
                img[6:20, 6:20, 2] = 20
                frame = av.VideoFrame.from_ndarray(img, format="rgb24")
                frame.pts = i
                for packet in stream.encode(frame):
                    container.mux(packet)
            for packet in stream.encode():
                container.mux(packet)

        node_dir = self.root / "sd" / "session_n1"
        node_dir.mkdir(parents=True)
        (node_dir / "stream_0001.ts").write_bytes(ts_path.read_bytes())
        frames, stats = index_files([node_dir / "stream_0001.ts"])
        with (node_dir / "frames.csv").open("w", newline="") as file:
            writer = csv.writer(file)
            writer.writerow(["frame_index", "pts_ticks", "arrival_node_clock", "byte_offset", "segment", "keyframe"])
            for k, f in enumerate(frames):
                arrival = start_node + k / fps + exposure_delay
                writer.writerow([k, f.pts, f"{arrival:.9f}", f.offset, 1, int(f.keyframe)])
        led_flashes = []
        for bid, ons, offs, trig in (("n1_1", burst1_on, burst1_off, "start"), ("n1_2", burst2_on, burst2_off, "periodic")):
            for i, (on_t, off_t) in enumerate(zip(ons, offs), 1):
                led_flashes.append({"burst": bid, "phase": f"ON_{i}", "node_clock": on_t, "trigger": trig, "gpio": 17})
                led_flashes.append({"burst": bid, "phase": f"OFF_{i}", "node_clock": off_t, "trigger": trig, "gpio": 17})
        (node_dir / "node.json").write_text(json.dumps({
            "recording_id": "session_n1", "complete": True, "camera": {"label": "simulated"},
            "stream_stats": stats, "led": {"enabled": True, "gpio": 17, "backend": "simulated"},
            "led_flashes": led_flashes, "segments": [{"file": "stream_0001.ts"}],
        }))

        # Create session with ZERO screen flashes + Neon_Scene synced via Neon_ClockOffset.
        root = self.root / "led_session"
        raw = root / "raw"
        raw.mkdir(parents=True)
        nt = np.arange(start_node - 2, start_node + 15, 2.0)
        lsl_start = float(start_node + laptop_minus_node(start_node))
        phone0 = 1_790_000_000.0
        neon_phone = phone0 + np.arange(60) / 10.0
        neon_lsl = lsl_start + np.arange(60) / 10.0
        neon_video = raw / "Neon_Scene.mp4"
        vw = cv2.VideoWriter(str(neon_video), cv2.VideoWriter_fourcc(*"mp4v"), 10, (64, 48))
        for _ in range(60):
            vw.write(np.full((48, 64, 3), 40, np.uint8))
        vw.release()
        with (raw / "Neon_Scene.frames.csv").open("w", newline="") as file:
            w = csv.writer(file)
            w.writerow(["frame_index", "lsl_timestamp", "source_unix_seconds"])
            for i, (lt, pt) in enumerate(zip(neon_lsl + 0.08, neon_phone)):
                w.writerow([i, f"{lt:.9f}", f"{pt:.9f}"])
        with XdfWriter(raw / "streams.xdf") as writer:
            h_node = ("<info><name>GoProNode_n1_Frames</name><type>VideoFrameClock</type><channel_count>2</channel_count>"
                      "<nominal_srate>0</nominal_srate><channel_format>double64</channel_format>"
                      "<source_id>gopro-node-n1-session_n1</source_id></info>")
            sid = writer.add_stream(h_node, "double64", 2)
            for t in nt:
                writer.write_clock_offset(sid, t, laptop_minus_node(t))
            writer.write_samples(sid, nt, np.zeros((len(nt), 2)))

            h_neon = ("<info><name>Neon_Scene_Frames</name><type>VideoFrameClock</type><channel_count>2</channel_count>"
                      "<nominal_srate>0</nominal_srate><channel_format>double64</channel_format>"
                      "<source_id>neon-scene</source_id></info>")
            nsid = writer.add_stream(h_neon, "double64", 2)
            writer.write_clock_offset(nsid, float(neon_lsl[0]), 0.0)
            writer.write_samples(nsid, neon_lsl + 0.08, np.column_stack([np.arange(60), neon_phone]))

            labels = ["lsl_minus_phone", "pc_unix_minus_phone", "pc_unix_minus_lsl", "round_trip_min", "round_trip_median", "measurements"]
            ch = "".join(f"<channel><label>{l}</label></channel>" for l in labels)
            h_off = (f"<info><name>Neon_ClockOffset</name><type>ClockOffset</type><channel_count>6</channel_count>"
                     f"<nominal_srate>0</nominal_srate><channel_format>double64</channel_format><desc><channels>{ch}</channels></desc></info>")
            osid = writer.add_stream(h_off, "double64", 6)
            cp = phone0 + np.array([0.0, 3.0, 6.0])
            cl = lsl_start + np.array([0.0, 3.0, 6.0])
            off = cl - cp
            writer.write_samples(osid, cl, np.column_stack([off, off, np.zeros(3), np.full(3, 0.004), np.full(3, 0.005), np.full(3, 40.0)]))

        manifest = {
            "finished": "test", "sync_flashes": [],
            "videos": [{"name": "Neon_Scene", "file": "Neon_Scene.mp4", "frame_times": "Neon_Scene.frames.csv", "frames": 60, "fps": 10}],
            "gopro_recordings": [],
            "gopro_nodes": [{"slot": "GoPro_1", "node": "n1", "address": "127.0.0.1", "recording_id": "session_n1"}],
        }
        (raw / "session.json").write_text(json.dumps(manifest))

        # Full automatic ingest + LED calibration + synced XDF + combined MP4 with NO screen flash!
        results, failures = ingest_session(root, from_dir=self.root / "sd", export=True)
        self.assertEqual(failures, [])
        self.assertEqual(len(results), 1)
        cal = json.loads((root / "sync_diagnostics" / "sync_calibration.json").read_text())
        gp = cal["videos"]["GoPro_1_n1.mp4"]
        self.assertEqual(gp["flash_source"], "node_led")
        self.assertEqual(gp["model"], "piecewise_bursts")
        self.assertEqual(gp["bursts_calibrated"], 2)
        self.assertAlmostEqual(gp["validation"]["offset_ms"], -exposure_delay * 1000, delta=6.0)
        self.assertEqual(cal["videos"]["Neon_Scene.mp4"]["model"], "clock_only")
        self.assertEqual(cal["videos"]["Neon_Scene.mp4"]["clock"], "neon_phone_clock")
        self.assertTrue((root / "sync_streams.xdf").exists())
        self.assertTrue((root / "combined.mp4").exists())
        synced, _ = pyxdf.load_xdf(str(root / "sync_streams.xdf"), synchronize_clocks=False, dejitter_timestamps=False)
        gp_stream = next(s for s in synced if s["info"]["name"] == ["GoPro_1_n1_Frames"])
        expected_first = start_node + laptop_minus_node(start_node)
        self.assertAlmostEqual(float(gp_stream["time_stamps"][0]), expected_first, delta=0.008)


class NodeModeSessionTests(unittest.TestCase):
    """Recorder in node mode against a real node over HTTP/UDP, then ingest by download."""

    def setUp(self):
        from gopro_node import Node, SimulatedSource, make_server
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        source = SimulatedSource(make_ts(self.root / "clip.ts", frames=90), free_port())
        self.node = Node("n1", self.root / "node", source, source.port, min_free_gb=0)
        self.server = make_server(self.node, "127.0.0.1", 0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.config = self.root / "nodes.json"
        self.config.write_text(json.dumps({"preview_base_port": free_port(), "nodes": [
            {"name": "n1", "address": "127.0.0.1", "port": self.server.server_address[1]}]}))

    def tearDown(self):
        self.node.stop()
        self.server.shutdown()
        self.server.server_close()
        self.folder.cleanup()
        # Destroy this session's LSL outlets now, not inside a later test's worker thread.
        gc.collect()

    def record(self):
        import record_session
        code = record_session.main(["--no-neon", "--no-external-lsl", "--gopro-nodes", str(self.config),
                                    "--duration", "4", "--out-dir", str(self.root / "rec"), "--label", "nodes"])
        path = next((self.root / "rec").iterdir())
        return code, path, json.loads((path / "raw" / "session.json").read_text())

    def test_record_then_download_and_ingest(self):
        code, path, manifest = self.record()
        self.assertEqual(code, 0)
        self.assertEqual(manifest["gopro_transport"], "raspberry_pi_nodes")
        entry = manifest["gopro_nodes"][0]
        self.assertTrue(entry["stopped"]["complete"])
        self.assertIn("exports_deferred", manifest)
        results, failures = ingest_session(path)
        self.assertEqual(failures, [])
        self.assertEqual(results[0]["frames"], entry["stopped"]["frames"])
        manifest = json.loads((path / "raw" / "session.json").read_text())
        self.assertTrue(manifest["combined_videos"])
        self.assertTrue((path / "raw" / "nodes" / entry["recording_id"] / "stream_0001.ts").exists())

    def test_recording_left_by_an_earlier_session_is_stopped_and_kept(self):
        self.node.start("earlier", "GoPro_1")
        code, _path, manifest = self.record()
        self.assertEqual(code, 0)
        entry = manifest["gopro_nodes"][0]
        self.assertEqual(entry["stopped_previous_recording"]["session"], "earlier")
        self.assertTrue((self.root / "node" / "earlier_n1" / "node.json").exists())
        self.assertNotEqual(entry["recording_id"], "earlier_n1")

    def test_lost_stop_request_is_completed_by_ingest(self):
        import record_session
        with patch.object(record_session.NodeClient, "stop", side_effect=ConnectionError("Wi-Fi down")):
            code, path, _manifest = self.record()
        self.assertEqual(code, 1)  # reported: the node may still be recording
        self.assertIsNotNone(self.node.run)
        results, failures = ingest_session(path, export=False)
        self.assertEqual(failures, [])
        self.assertIsNone(self.node.run)
        self.assertGreater(results[0]["frames"], 0)


if __name__ == "__main__":
    unittest.main()
