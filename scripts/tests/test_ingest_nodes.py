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
from tests.ts_helpers import free_port, make_ts
from ts_frames import index_files
from xdf_writer import XdfWriter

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
        frames, ideal = node_recording(self.root / "sd" / "session_n1", [clip])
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
        code, path, manifest = self.record()
        self.assertEqual(code, 0)
        entry = manifest["gopro_nodes"][0]
        self.assertEqual(entry["stopped_previous_recording"]["session"], "earlier")
        self.assertTrue((self.root / "node" / "earlier_n1" / "node.json").exists())
        self.assertNotEqual(entry["recording_id"], "earlier_n1")

    def test_lost_stop_request_is_completed_by_ingest(self):
        import record_session
        with patch.object(record_session.NodeClient, "stop", side_effect=ConnectionError("Wi-Fi down")):
            code, path, manifest = self.record()
        self.assertEqual(code, 1)  # reported: the node may still be recording
        self.assertIsNotNone(self.node.run)
        results, failures = ingest_session(path, export=False)
        self.assertEqual(failures, [])
        self.assertIsNone(self.node.run)
        self.assertGreater(results[0]["frames"], 0)


if __name__ == "__main__":
    unittest.main()
