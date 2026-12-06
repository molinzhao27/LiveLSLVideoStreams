import csv
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import cv2
import matplotlib
matplotlib.use("Agg")
import numpy as np
import pyxdf
from pylsl import StreamInfo, StreamOutlet, local_clock

import record_session as app


def read_streams(path):
    streams, _ = pyxdf.load_xdf(str(path), synchronize_clocks=False, dejitter_timestamps=False)
    return {s["info"]["name"][0]: s for s in streams}


class NodeAndNeonClockTests(unittest.TestCase):
    def test_neon_offset_uses_fastest_round_trips_and_maps_phone_to_lsl(self):
        estimate = MagicMock()
        # PC Unix minus phone, in ms; slow round trips carry asymmetric delay.
        estimate.time_offset_ms.measurements = [250, 250, 251, 249, 280, 300]
        estimate.roundtrip_duration_ms.measurements = [4, 4, 5, 5, 60, 90]
        values = app.neon_offset_sample(estimate, pc_unix_minus_lsl=1000.)
        self.assertAlmostEqual(values[1], .25)
        self.assertAlmostEqual(values[0], .25 - 1000.)  # lsl = phone + values[0]
        self.assertEqual(values[3], .004)
        self.assertEqual(values[5], 6)

    def test_gopro_nodes_config_is_validated(self):
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "nodes.json"
            config.write_text(json.dumps({"preview_base_port": 9000, "nodes": [
                {"name": "cam1", "address": "192.168.50.11"}, {"name": "cam2", "address": "192.168.50.12", "port": 8100}]}))
            args = app.parse_args(["--gopro-nodes", str(config)])
            self.assertEqual([n["port"] for n in args.node_list], [8000, 8100])
            self.assertEqual(args.node_preview_port, 9000)
            config.write_text(json.dumps({"nodes": [{"name": "cam1", "address": "a"}, {"name": "cam1", "address": "b"}]}))
            with self.assertRaises(SystemExit):
                app.parse_args(["--gopro-nodes", str(config)])


class RecordingTests(unittest.TestCase):
    def test_failed_session_startup_closes_xdf(self):
        with tempfile.TemporaryDirectory() as folder:
            writer = app.XdfWriter(Path(folder) / "partial.xdf")
            with patch.object(app, "XdfWriter", return_value=writer), \
                    patch.object(app.Session, "save_manifest", side_effect=OSError("manifest failed")):
                with self.assertRaisesRegex(OSError, "manifest failed"):
                    app.Session(app.parse_args(["--out-dir", folder]))
            self.assertTrue(writer._f.closed)

    def test_stop_wakes_producers_before_saving_boundaries(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video"]))
            try:
                def stop_cameras():
                    self.assertTrue(session.stop.is_set())
                    raise OSError("slow or failed storage")

                with patch.object(session, "stop_gopros", side_effect=stop_cameras):
                    with self.assertRaises(OSError):
                        session.request_stop()
            finally:
                session.close()

    def test_repeated_close_preserves_completed_recording_and_manifest(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video"]))
            session.close()
            before = {name: (session.raw_path / name).read_bytes() for name in ("session.json", "streams.xdf")}
            session.close()
            self.assertFalse(session.errors)
            for name, contents in before.items():
                self.assertEqual((session.raw_path / name).read_bytes(), contents)

    def test_manifest_retry_does_not_repeat_stop_marker_or_exports(self):
        for failed_write in (1, 2):
            with self.subTest(failed_write=failed_write), tempfile.TemporaryDirectory() as folder:
                session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video"]))
                save = session.save_manifest
                writes = 0

                def save_once_recovered():
                    nonlocal writes
                    writes += 1
                    if writes == failed_write:
                        raise OSError("temporary manifest failure")
                    save()

                with patch.object(session, "save_manifest", side_effect=save_once_recovered), \
                        patch.object(session, "_export_recording") as export:
                    with self.assertRaisesRegex(OSError, "temporary manifest failure"):
                        session.close()
                    self.assertFalse(session._closed)
                    original = (session.raw_path / "streams.xdf").read_bytes()
                    session.close()
                    self.assertEqual(export.call_count, 1)
                self.assertEqual((session.raw_path / "streams.xdf").read_bytes(), original)
                events = read_streams(session.raw_path / "streams.xdf")["Session_Events"]["time_series"]
                self.assertEqual(events, [["SESSION_STOP"]])
                manifest = json.loads((session.raw_path / "session.json").read_text())
                self.assertTrue(manifest["finished"])
                self.assertTrue(manifest["xdf_finalized"])
                self.assertTrue(session._closed)

    def test_failed_xdf_footer_is_reported_and_skips_automatic_exports(self):
        from sync_xdf import export_synced_xdf
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder]))
            with patch.object(session.writer, "_write_footer", side_effect=OSError("footer write failed")), \
                    patch.object(session, "_export_recording") as export:
                session.close()
                session.close()
            export.assert_not_called()
            self.assertTrue(session.writer._f.closed)
            manifest = json.loads((session.raw_path / "session.json").read_text())
            self.assertTrue(manifest["finished"])
            self.assertFalse(manifest["xdf_finalized"])
            self.assertEqual(manifest["errors"][0]["source"], "XDF finalization")
            with self.assertRaisesRegex(ValueError, "Source XDF finalization failed"):
                export_synced_xdf(session.path)

    def test_shutdown_save_failure_stops_workers_and_closes_xdf(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video"]))
            session.gopro_targets = {"GoPro_1"}
            session.start_gopros()
            cleaned_up = threading.Event()
            ready = threading.Event()

            def producer():
                ready.set()
                session.stop.wait(2)
                cleaned_up.set()

            worker = session.spawn("Test producer", producer)
            self.assertTrue(ready.wait(2))
            with patch.object(session, "save_manifest", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    session.close()
            self.assertTrue(session.stop.is_set())
            self.assertFalse(worker.is_alive())
            self.assertTrue(cleaned_up.is_set())
            self.assertTrue(session.writer._f.closed)
            self.assertEqual(session.errors[0]["source"], "Stop recording")
            self.assertIn("SESSION_STOP", read_streams(session.raw_path / "streams.xdf")["Session_Events"]["time_series"][-1])

    def test_stop_marker_failure_still_finalizes_xdf(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video"]))
            session.marker("SESSION_START")
            with patch.object(session, "marker", side_effect=OSError("marker write failed")):
                session.close()
            self.assertTrue(session.writer._f.closed)
            self.assertEqual(session.errors[0]["source"], "Session stop marker")
            self.assertEqual(len(read_streams(session.raw_path / "streams.xdf")["Session_Events"]["time_stamps"]), 1)

    def run_mock_lsl(self, session, inlets):
        """Run consumers synchronously so discovery/retry tests need no timing sleeps."""
        info = StreamInfo("TestExternal", "EEG", 1, 0, "float32", "test-external")
        errors = []
        attempts = []

        def spawn(name, consume, discovered):
            attempts.append(discovered)
            try:
                consume(discovered)
            except Exception as exc:
                errors.append(exc)
            if len(attempts) == len(inlets):
                session.stop.set()
            worker = MagicMock()
            worker.is_alive.return_value = False
            return worker

        for inlet in inlets:
            inlet.info.return_value = info
            inlet.samples_available.return_value = 0
        with patch.object(app, "StreamInlet", side_effect=inlets), \
                patch.object(app, "resolve_streams", return_value=[info]), \
                patch.object(session, "spawn", side_effect=spawn), \
                patch.object(session.stop, "wait", return_value=False):
            app.external_lsl_worker(session)
        return errors

    def test_external_lsl_drains_shutdown_backlog_without_chasing_new_samples(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video"]))
            inlet = MagicMock()
            inlet.time_correction.return_value = 0.0
            reads = 0

            def pull(**kwargs):
                nonlocal reads
                reads += 1
                if reads == 1:
                    session.stop.set()
                    inlet.samples_available.return_value = 5000
                    return [[1.0]], [10.0]
                count = kwargs["max_samples"]
                self.assertEqual(kwargs["timeout"], 0)
                return [[float(reads)]] * count, [10.0 + reads] * count

            inlet.pull_chunk.side_effect = pull
            try:
                self.assertEqual(self.run_mock_lsl(session, [inlet]), [])
            finally:
                session.close()
            stream = read_streams(session.raw_path / "streams.xdf")["TestExternal"]
            self.assertEqual(len(stream["time_stamps"]), 5001)
            self.assertEqual(reads, 3)
            inlet.samples_available.assert_called_once()

    def test_neon_setup_failure_closes_connected_device(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video"]))
            device = MagicMock()
            try:
                with patch.object(app, "connect_neon", return_value=device), \
                        patch.object(app, "VideoSink", side_effect=OSError("stream setup failed")):
                    with self.assertRaisesRegex(OSError, "stream setup failed"):
                        app.neon_worker(session)
                device.recording_stop_and_save.assert_not_called()
                device.close.assert_called_once()
            finally:
                session.close()

    def test_neon_sink_close_failure_still_saves_phone_recording(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video", "--record-gaze-overlay"]))
            device = MagicMock()
            device.recording_start.return_value = "owned-recording"
            sinks = [MagicMock(), MagicMock()]
            sinks[0].close.side_effect = OSError("CSV flush failed")

            def receive(**kwargs):
                session.stop.set()
                return None

            device.receive_scene_video_frame.side_effect = receive
            try:
                with patch.object(app, "connect_neon", return_value=device), \
                        patch.object(app, "VideoSink", side_effect=sinks), \
                        patch.object(session, "spawn", return_value=MagicMock()):
                    with self.assertRaisesRegex(OSError, "CSV flush failed"):
                        app.neon_worker(session)
                for sink in sinks:
                    sink.close.assert_called_once()
                device.recording_stop_and_save.assert_called_once()
                device.close.assert_called_once()
            finally:
                session.close()

    def test_video_sink_release_failure_still_closes_csv_and_records_count(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video"]))
            sink = app.VideoSink(session, "TestCamera", 30)
            sink.writer = MagicMock()
            sink.writer.release.side_effect = OSError("encoder close failed")
            sink.file = MagicMock()
            sink.count = 7
            try:
                with self.assertRaisesRegex(OSError, "encoder close failed"):
                    sink.close()
                sink.file.close.assert_called_once()
                self.assertEqual(session.manifest["videos"][0]["frames"], 7)
            finally:
                session.args.no_combined_video = True
                session.close()

    def test_gopro_decode_failures_trigger_stall_and_cleanup(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video"]))
            camera = MagicMock(label="TestCamera", base_url="http://camera", host_ip="127.0.0.1")
            camera.webcam_start_auto.return_value = {"port": 8554}
            capture = MagicMock()
            capture.isOpened.return_value = True
            capture.grab.side_effect = [True, True, RuntimeError("loop never checked the stall")]
            capture.retrieve.return_value = (False, None)
            try:
                with patch("cv2.VideoCapture", return_value=capture), \
                        patch("gopro_control.GoProHttp"), patch.object(session, "spawn"), \
                        patch.object(app.time, "monotonic", side_effect=[0, 100, 200]):
                    with self.assertRaisesRegex(RuntimeError, "Video stalled"):
                        app.gopro_worker(session, camera, 0)
                capture.release.assert_called_once()
                camera.webcam_stop.assert_called_once()
            finally:
                session.close()

    def test_gopro_status_storage_errors_are_not_treated_as_network_errors(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video"]))
            camera = MagicMock(label="TestCamera", base_url="http://camera", host_ip="127.0.0.1")
            camera.webcam_start_auto.return_value = {"port": 8554}
            capture = MagicMock()
            capture.grab.side_effect = lambda: session.stop.set()
            status_camera = MagicMock()
            status_camera.raw_status.return_value = {}
            try:
                with patch("cv2.VideoCapture", return_value=capture), \
                        patch("gopro_control.GoProHttp", return_value=status_camera), \
                        patch.object(session, "spawn") as spawn:
                    app.gopro_worker(session, camera, 0)
                _, poll_status, client = spawn.call_args.args
                session.stop.clear()
                with patch.object(session, "push", side_effect=OSError("disk full")), \
                        patch.object(session.stop, "wait", side_effect=lambda _: session.stop.set()):
                    with self.assertRaisesRegex(OSError, "disk full"):
                        poll_status(client)
            finally:
                session.close()

    def test_gopro_cleanup_failure_still_stops_camera(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video"]))
            camera = MagicMock(label="TestCamera", base_url="http://camera", host_ip="127.0.0.1")
            camera.webcam_start_auto.return_value = {"port": 8554}
            capture = MagicMock()
            capture.grab.side_effect = lambda: session.stop.set()
            capture.release.side_effect = OSError("decoder release failed")
            recorder = MagicMock()
            try:
                with patch("cv2.VideoCapture", return_value=capture), \
                        patch.object(app, "GoProRecorder", return_value=recorder), \
                        patch("gopro_control.GoProHttp"), patch.object(session, "spawn"):
                    with self.assertRaisesRegex(OSError, "decoder release failed"):
                        app.gopro_worker(session, camera, 0)
                recorder.close.assert_called_once()
                camera.webcam_stop.assert_called_once()
            finally:
                session.close()

    def test_external_lsl_retries_failed_connection(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video"]))
            first, second = MagicMock(), MagicMock()
            first.open_stream.side_effect = app.LslTimeoutError("connection timed out")
            second.time_correction.return_value = 0.0

            def pull(**kwargs):
                session.stop.set()
                return [[42.0]], [local_clock()]

            second.pull_chunk.side_effect = pull
            try:
                errors = self.run_mock_lsl(session, [first, second])
                self.assertEqual(len(errors), 1)
                self.assertIsInstance(errors[0], app.LslTimeoutError)
                first.close_stream.assert_called_once()
                second.close_stream.assert_called_once()
            finally:
                session.close()
            stream = read_streams(session.raw_path / "streams.xdf")["TestExternal"]
            np.testing.assert_array_equal(stream["time_series"], [[42.0]])

    def test_external_lsl_keeps_one_consumer_for_an_active_stream(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video"]))
            info = StreamInfo("TestExternal", "EEG", 1, 0, "float32", "test-external")
            worker = MagicMock()
            worker.is_alive.return_value = True
            discoveries = 0

            def resolve(**kwargs):
                nonlocal discoveries
                discoveries += 1
                if discoveries == 3:
                    session.stop.set()
                return [info]

            try:
                with patch.object(app, "resolve_streams", side_effect=resolve), \
                        patch.object(session, "spawn", return_value=worker) as spawn, \
                        patch.object(session.stop, "wait", return_value=False):
                    app.external_lsl_worker(session)
                spawn.assert_called_once()
            finally:
                session.close()

    def test_clock_query_timeout_does_not_drop_samples(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video"]))
            inlet = MagicMock()
            inlet.time_correction.side_effect = app.LslTimeoutError("clock timed out")

            def pull(**kwargs):
                session.stop.set()
                return [[42.0]], [local_clock()]

            inlet.pull_chunk.side_effect = pull
            try:
                self.assertEqual(self.run_mock_lsl(session, [inlet]), [])
            finally:
                session.close()
            stream = read_streams(session.raw_path / "streams.xdf")["TestExternal"]
            np.testing.assert_array_equal(stream["time_series"], [[42.0]])

    def test_clock_offset_write_failure_propagates_and_closes_inlet(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video"]))
            inlet = MagicMock()
            inlet.time_correction.return_value = 0.0
            try:
                with patch.object(session.writer, "write_clock_offset", side_effect=OSError("disk full")):
                    errors = self.run_mock_lsl(session, [inlet])
                self.assertEqual(len(errors), 1)
                self.assertIsInstance(errors[0], OSError)
                inlet.pull_chunk.assert_not_called()
                inlet.close_stream.assert_called_once()
            finally:
                session.close()

    def test_shutdown_automatically_calibrates_then_exports_after_flash(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder]))
            sink = app.VideoSink(session, "Neon_Scene", 30)
            sink.write(np.zeros((48, 64, 3), np.uint8), local_clock())
            sink.close()
            session.manifest["sync_flashes"] = [{"phase": "BEGIN"}]
            order = []

            def calibrate(path, **kwargs):
                self.assertTrue(kwargs["automatic"])
                self.assertTrue(json.loads((path/"raw/session.json").read_text())["finished"])
                self.assertIn("Neon_Scene_Frames", read_streams(path/"raw/streams.xdf"))
                order.append("calibrate")

            def export(path):
                order.append("xdf")
                return path/"sync_streams.xdf"

            def combine(path, **kwargs):
                self.assertTrue(kwargs["require_calibration"])
                order.append("combine")

            with patch("calibrate_sync.calibrate_session", side_effect=calibrate), \
                    patch("sync_xdf.export_synced_xdf", side_effect=export), \
                    patch("combine_videos.combine_session", side_effect=combine):
                session.close()
            self.assertEqual(order, ["calibrate", "xdf", "combine"])
            self.assertEqual(session.manifest["video_sync"]["xdf"], "sync_streams.xdf")

    def test_failed_auto_calibration_keeps_recordings_without_synced_xdf(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video"]))
            sink = app.VideoSink(session, "Neon_Scene", 30)
            sink.write(np.zeros((48, 64, 3), np.uint8), local_clock())
            sink.close()
            session.manifest["sync_flashes"] = [{"phase": "BEGIN"}]
            with patch("calibrate_sync.calibrate_session", side_effect=ValueError("Missing flash")), \
                    patch("sync_xdf.export_synced_xdf") as export:
                session.close()
            export.assert_not_called()
            self.assertEqual(session.manifest["video_sync"]["status"], "calibration_failed")
            self.assertIn("Neon_Scene_Frames", read_streams(session.path/"raw/streams.xdf"))
            self.assertTrue((session.raw_path/"Neon_Scene.mp4").exists())

    def test_sync_flash_draws_before_timestamping_and_saves_three_pulses(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder]))
            plotting = MagicMock()
            flash = app.SyncFlash(session, pyplot=plotting)
            try:
                flash.start()
                figure = flash.figure
                for _ in range(7):
                    with patch("record_session.time.monotonic", return_value=flash.due):
                        flash.tick()
                self.assertIsNone(flash.figure)
                phases = [entry["phase"] for entry in session.manifest["sync_flashes"]]
                self.assertEqual(phases, ["BEGIN","ON_1","OFF_1","ON_2","OFF_2","ON_3","OFF_3","END"])
                self.assertEqual(figure.canvas.draw.call_count, 7)
                self.assertEqual(figure.canvas.flush_events.call_count, 7)
                self.assertTrue(all("SYNC_FLASH" in session.neon_events.get_nowait() for _ in phases))
            finally:
                session.close()

    def test_gopro_group_buttons_split_clips_emit_titles_and_export_common_timeline(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--view", "--manual-gopro-recording", "--sync-gopro-videos"]))
            session.gopro_targets = {f"GoPro_{i+1}" for i in range(4)}
            recorders = [app.GoProRecorder(session, name) for name in sorted(session.gopro_targets)]
            frame = np.zeros((48, 64, 3), np.uint8)
            base = local_clock()
            try:
                for recorder in recorders:
                    recorder.write(frame, base)
                self.assertFalse(session.manifest["videos"])
                for offset in (1, 3):
                    with patch.object(app, "local_clock", return_value=base+offset):
                        session.start_gopros()
                        session.start_gopros()  # Duplicate clicks are idempotent.
                    for i, recorder in enumerate(recorders):
                        recorder.write(frame, base+offset+.01+i*.01)
                    with patch.object(app, "local_clock", return_value=base+offset+1):
                        session.stop_gopros()
                        session.stop_gopros()
                    for recorder in recorders:
                        recorder.write(frame, base+offset+1.1)
                self.assertEqual(len(session.gopro_clips), 2)
                self.assertNotEqual(session.gopro_clips[0]["title"], session.gopro_clips[1]["title"])
            finally:
                for recorder in recorders:
                    recorder.close()
                session.close()
            self.assertEqual(len(session.manifest["videos"]), 8)
            self.assertTrue(all(v["frames"] == 1 for v in session.manifest["videos"]))
            self.assertEqual(len(session.manifest["aligned_videos"]), 8)
            for aligned in session.manifest["aligned_videos"]:
                self.assertEqual(aligned["frames"], 30)
                self.assertGreater(aligned["held_frames"], 0)
                capture = cv2.VideoCapture(str(session.raw_path / aligned["file"]))
                try:
                    self.assertEqual(int(capture.get(cv2.CAP_PROP_FRAME_COUNT)), 30)
                finally:
                    capture.release()
            streams = read_streams(session.raw_path / "streams.xdf")
            events = streams["Session_Events"]
            for i, clip in enumerate(session.gopro_clips):
                self.assertEqual(events["time_series"][2*i], ["GOPRO_RECORDING_START " + clip["title"]])
                self.assertEqual(events["time_series"][2*i+1], ["GOPRO_RECORDING_STOP " + clip["title"]])
                self.assertEqual(events["time_stamps"][2*i], clip["start_lsl"])
                self.assertEqual(events["time_stamps"][2*i+1], clip["stop_lsl"])

    def test_gopro_auto_start_waits_for_all_detected_cameras(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder]))
            session.gopro_targets = {"GoPro_1", "GoPro_2"}
            try:
                session.camera_ready("GoPro_1")
                self.assertFalse(session.gopro_clips)
                session.camera_ready("GoPro_2")
                self.assertEqual(len(session.gopro_clips), 1)
                session.stop_gopros()
                session.camera_ready("GoPro_1")
                self.assertEqual(len(session.gopro_clips), 1, "Stopped recordings must not restart themselves")
            finally:
                session.close()

    def test_gaze_overlay_matches_phone_time_and_scales_coordinates(self):
        frame = np.zeros((360, 640, 3), np.uint8)
        gaze = [(999, [320, 180, 1, 10.02]), (1000, [900, 600, 1, 10.5])]
        # Source is twice the preview resolution; arrival times are irrelevant.
        painted = app.gaze_on_scene(frame, 10, (1280, 720), gaze)
        red = (painted[:, :, 2] > 180) & (painted[:, :, 0] < 20)
        y, x = np.nonzero(red)
        self.assertGreater(len(x), 20)
        self.assertAlmostEqual(float(x.mean()), 160, delta=1)
        self.assertAlmostEqual(float(y.mean()), 90, delta=1)
        self.assertFalse(frame.any(), "Overlay must not change the original recording frame")
        for point in ([320, 180, 1, 11], [320, 180, 0, 10],
                      [float("nan"), 180, 1, 10], [1281, 180, 1, 10]):
            np.testing.assert_array_equal(app.gaze_on_scene(frame, 10, (1280, 720), [(0, point)]), frame)
        np.testing.assert_array_equal(app.gaze_on_scene(frame, 10, (1280, 720),
            [(0, [320,180,1,9.98]), (1, [320,180,0,10])]), frame)

    def test_optional_overlay_video_and_original_have_matching_clocks(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(app.main(["--simulate", "--record-gaze-overlay", "--duration", ".5", "--out-dir", folder]), 0)
            directory = next(Path(folder).iterdir())
            streams = read_streams(directory / "raw/streams.xdf")
            np.testing.assert_array_equal(streams["Neon_Scene_Frames"]["time_stamps"],
                                          streams["Neon_Scene_Gaze_Frames"]["time_stamps"])
            frames = []
            for name in ("Neon_Scene", "Neon_Scene_Gaze"):
                capture = cv2.VideoCapture(str(directory / "raw" / (name + ".mp4")))
                try:
                    ok, frame = capture.read()
                    self.assertTrue(ok)
                    frames.append(frame.astype(float))
                finally:
                    capture.release()
            self.assertGreater(np.abs(frames[0] - frames[1]).sum(), 1000)

    def test_external_streams_with_same_source_id_stay_separate(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--lsl-name", "CytonTest"]))
            outlets = [StreamOutlet(StreamInfo("CytonTest_"+name, kind, len(values), 0,
                        "float32", "openbcigui-"+session.path.name))
                       for name, kind, values in [("EEG", "EEG", [1,2]), ("Accel", "Accelerometer", [3,4,5]),
                                                  ("Analog", "Analog", [6])]]
            session.spawn("External LSL", app.external_lsl_worker, session)
            try:
                deadline = time.monotonic() + 12
                while time.monotonic() < deadline:
                    for outlet, values in zip(outlets, ([1,2], [3,4,5], [6])):
                        outlet.push_sample(values)
                    time.sleep(.04)
                    with session.preview_lock:
                        if len(session.series) == 3 and all(len(v) > 2 for v in session.series.values()):
                            break
                else:
                    self.fail("Not all Cyton test streams arrived")
                with session.preview_lock:
                    self.assertEqual(sorted(len(v[-1][1]) for v in session.series.values()), [1,2,3])
            finally:
                session.close()
            streams = read_streams(session.raw_path / "streams.xdf")
            self.assertEqual(set(streams), {"Session_Events", "CytonTest_EEG", "CytonTest_Accel", "CytonTest_Analog"})

    def test_four_cameras_neon_eeg_and_video_timing_roundtrip(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(app.main(["--simulate", "--duration", "1.2", "--out-dir", folder]), 0)
            directory = next(Path(folder).iterdir())
            streams = read_streams(directory / "raw/streams.xdf")
            manifest = json.loads((directory / "raw/session.json").read_text())
            self.assertEqual(set(streams), {"Session_Events", "Cyton_EEG", "Cyton_Accel", "Neon_Gaze",
                                           *[v["name"] + "_Frames" for v in manifest["videos"]],
                                           *[f"GoPro_{i}_StreamFrames" for i in range(1, 5)]})
            self.assertFalse(manifest["errors"])
            self.assertTrue(manifest["finished"])
            for stream in streams.values():
                self.assertEqual(int(stream["footer"]["info"]["sample_count"][0]), len(stream["time_stamps"]))
            self.assertEqual(len(manifest["videos"]), 5)
            self.assertGreater(len(streams["Cyton_EEG"]["time_stamps"]), 100)
            for video in manifest["videos"]:
                capture = cv2.VideoCapture(str(directory / "raw" / video["file"]))
                try:
                    frames = 0
                    while capture.read()[0]:
                        frames += 1
                finally:
                    capture.release()
                with (directory / "raw" / video["frame_times"]).open() as file:
                    rows = list(csv.DictReader(file))
                if video["name"].startswith("GoPro_"):
                    self.assertTrue(all(row["source_unix_seconds"] == "" for row in rows))
                else:
                    self.assertTrue(all(float(row["source_unix_seconds"]) > 0 for row in rows))
                clock = streams[video["name"] + "_Frames"]
                self.assertGreater(frames, 5)
                self.assertEqual(frames, len(rows))
                self.assertEqual(frames, video["frames"])
                np.testing.assert_array_equal(clock["time_series"][:, 0], np.arange(frames))
                np.testing.assert_allclose(clock["time_stamps"], [float(r["lsl_timestamp"]) for r in rows], rtol=0, atol=1e-8)
            title = manifest["gopro_recordings"][0]["title"]
            self.assertEqual(streams["Session_Events"]["time_series"], [["SESSION_START"],
                ["GOPRO_RECORDING_START " + title], ["GOPRO_RECORDING_STOP " + title], ["SESSION_STOP"]])

    def test_preview_records_while_rendering(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(app.main(["--simulate", "--view", "--duration", ".8", "--out-dir", folder]), 0)
            directory = next(Path(folder).iterdir())
            manifest = json.loads((directory / "raw/session.json").read_text())
            self.assertTrue(all(v["frames"] > 0 for v in manifest["videos"]))

    def test_failed_video_writer_is_reported_and_xdf_finalized(self):
        with tempfile.TemporaryDirectory() as folder:
            writer = MagicMock()
            writer.isOpened.return_value = False
            with patch("cv2.VideoWriter", return_value=writer):
                code = app.main(["--simulate", "--duration", ".2", "--out-dir", folder])
            self.assertEqual(code, 1)
            directory = next(Path(folder).iterdir())
            manifest = json.loads((directory / "raw/session.json").read_text())
            self.assertIn("Could not open MP4 writer", manifest["errors"][0]["error"])
            self.assertTrue(manifest["finished"])
            writer.release.assert_called()
            self.assertIn("SESSION_STOP", read_streams(directory / "raw/streams.xdf")["Session_Events"]["time_series"][-1])

    def test_late_external_lsl_stream_is_recorded_without_duplicate_owned_streams(self):
        with tempfile.TemporaryDirectory() as folder:
            args = app.parse_args(["--out-dir", folder, "--no-gopro", "--no-neon", "--lsl-name", "IntegrationLate"])
            session = app.Session(args)
            session.spawn("External LSL", app.external_lsl_worker, session)
            outlet = None
            try:
                time.sleep(1.2)
                info = StreamInfo("IntegrationLate", "EEG", 2, 0, "float32", "integration-late-" + session.path.name)
                outlet = StreamOutlet(info)
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    outlet.push_sample([1.25, -2.5], local_clock())
                    time.sleep(.03)
                    with session.preview_lock:
                        if any(len(values) > 3 for key, values in session.series.items() if key.startswith("LSL:")):
                            break
                else:
                    self.fail("Late stream did not arrive")
            finally:
                session.close()
            streams = read_streams(session.raw_path / "streams.xdf")
            self.assertEqual(set(streams), {"Session_Events", "IntegrationLate"})
            np.testing.assert_allclose(streams["IntegrationLate"]["time_series"],
                                       np.tile([1.25, -2.5], (len(streams["IntegrationLate"]["time_stamps"]), 1)))

    def test_cyton_drains_final_samples_and_releases_board(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--cyton-port", "COM_TEST"]))
            board = MagicMock()
            from brainflow.board_shim import BoardShim
            description = BoardShim.get_board_descr(0)
            data = np.arange(48, dtype=float).reshape(24, 2)
            data[22] = [time.time(), time.time() + .004]
            def get_data():
                session.stop.set()
                return data
            board.get_board_data.side_effect = get_data
            with patch("brainflow.board_shim.BoardShim") as shim:
                shim.return_value = board
                shim.get_sampling_rate.return_value = 250
                shim.get_timestamp_channel.return_value = 22
                shim.get_num_rows.return_value = 24
                shim.get_board_descr.return_value = description
                try:
                    app.cyton_worker(session)
                finally:
                    session.close()
            board.stop_stream.assert_called_once()
            board.release_session.assert_called_once()
            streams = read_streams(session.raw_path / "streams.xdf")
            self.assertEqual(len(streams["Cyton_EEG"]["time_stamps"]), 4)
            np.testing.assert_allclose(streams["Cyton_EEG"]["time_stamps"][:2], data[22] + session.unix_to_lsl)
            expected_rows = {"EEG": list(range(1, 9)), "Accel": [9, 10, 11], "Analog": [19, 20, 21],
                             "Other": list(range(12, 19)), "Package": [0], "Timestamp": [22], "Markers": [23]}
            self.assertEqual(set(streams), {"Session_Events", "Cyton_Raw", *["Cyton_"+key for key in expected_rows]})
            for name, indices in expected_rows.items():
                np.testing.assert_allclose(streams["Cyton_"+name]["time_series"][:2], data[indices].T)

    def test_neon_does_not_stop_recording_it_did_not_start(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--neon-address", "127.0.0.1"]))
            device = MagicMock()
            device.recording_start.side_effect = RuntimeError("already recording")
            with patch("pupil_labs.realtime_api.simple.Device", return_value=device):
                try:
                    with self.assertRaisesRegex(RuntimeError, "already recording"):
                        app.neon_worker(session)
                finally:
                    session.close()
            device.recording_stop_and_save.assert_not_called()
            device.close.assert_called_once()

    def test_fourth_gopro_uses_its_interface_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video"]))
            session.gopro_targets = {"GoPro_4"}
            session.start_gopros()
            camera = MagicMock()
            camera.label = "HERO13/0042"
            camera.base_url = "http://172.20.142.51:8080"
            camera.host_ip = "172.20.142.55"
            # Cameras may ignore the requested unique port and use 8554.
            camera.webcam_start_auto.return_value = {"port": 8554}
            capture = MagicMock()
            capture.isOpened.return_value = True
            capture.grab.return_value = True
            def retrieve():
                session.stop.set()
                return True, np.zeros((48, 64, 3), dtype=np.uint8)
            capture.retrieve.side_effect = retrieve
            status_camera = MagicMock()
            status_camera.raw_status.return_value = {}
            with patch("cv2.VideoCapture", return_value=capture) as capture_factory, \
                 patch("gopro_control.GoProHttp", return_value=status_camera):
                try:
                    app.gopro_worker(session, camera, 3)
                finally:
                    session.close()
            camera.webcam_start_auto.assert_called_once_with(port=8557, resolution=None)
            self.assertIn("udp://@172.20.142.55:8554", capture_factory.call_args.args[0])
            capture.release.assert_called_once()
            camera.webcam_stop.assert_called_once()
            streams = read_streams(session.raw_path / "streams.xdf")
            recorded = next(v for v in session.manifest["videos"] if v.get("camera_slot") == "GoPro_4")
            self.assertEqual(len(streams[recorded["name"] + "_Frames"]["time_stamps"]), 1)

    def test_neon_saves_original_timestamps_and_stops_owned_recording(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--neon-address", "127.0.0.1"]))
            device = MagicMock()
            device.recording_start.return_value = "recording-123"
            gaze_sent = threading.Event()
            def gaze(**kwargs):
                if not gaze_sent.is_set():
                    gaze_sent.set()
                    return SimpleNamespace(x=100, y=200, worn=True, timestamp_unix_seconds=1234.5)
                time.sleep(.01)
                return None
            def frame(**kwargs):
                gaze_sent.wait(1)
                session.stop.set()
                return SimpleNamespace(bgr_pixels=np.zeros((48, 64, 3), np.uint8), timestamp_unix_seconds=1234.6)
            device.receive_gaze_datum.side_effect = gaze
            device.receive_scene_video_frame.side_effect = frame
            with patch("pupil_labs.realtime_api.simple.Device", return_value=device):
                try:
                    app.neon_worker(session)
                finally:
                    session.close()
            device.recording_stop_and_save.assert_called_once()
            device.close.assert_called_once()
            streams = read_streams(session.raw_path / "streams.xdf")
            np.testing.assert_allclose(streams["Neon_Gaze"]["time_series"][0], [100, 200, 1, 1234.5])
            self.assertEqual(streams["Neon_Scene_Frames"]["time_series"][0, 1], 1234.6)
            self.assertGreater(streams["Neon_Scene_Frames"]["time_stamps"][0], 1234.6)

    def test_external_lsl_writes_standard_sender_clock_offsets_for_pyxdf(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video"]))
            inlet = MagicMock()
            # Remote sender at t=10..110 s, laptop at +100,000 s with 50 ppm drift.
            remote_samples = np.array([10.0, 60.0, 110.0])
            offset_base, drift = 100_000.0, 50e-6
            def true_offset(t_remote):
                return offset_base + drift * t_remote
            state = {"t_remote": 10.0}
            def fake_local_clock():
                t = state["t_remote"]
                return t + true_offset(t)
            inlet.time_correction.side_effect = lambda **kw: true_offset(state["t_remote"])
            pulls = 0
            def pull(**kwargs):
                nonlocal pulls
                pulls += 1
                if pulls == 1:
                    t = remote_samples[0]
                    state["t_remote"] = remote_samples[1]
                    return [[1.0]], [t]
                if pulls == 2:
                    t = remote_samples[1]
                    state["t_remote"] = remote_samples[2]
                    return [[2.0]], [t]
                t = remote_samples[2]
                session.stop.set()
                return [[3.0]], [t]
            inlet.pull_chunk.side_effect = pull
            try:
                with patch.object(app, "local_clock", side_effect=fake_local_clock):
                    self.assertEqual(self.run_mock_lsl(session, [inlet]), [])
            finally:
                session.close()
            # Verify raw clock_times are on the sender clock (~10, 60, 110), not ~100,010.
            raw_ext = read_streams(session.raw_path / "streams.xdf")["TestExternal"]
            self.assertLess(max(abs(ct - 60.0) for ct in raw_ext["clock_times"]), 60.0)
            # Standard pyxdf clock sync MUST agree within <1 ms despite 100,000 s offset + 50 ppm drift!
            synced, _ = pyxdf.load_xdf(str(session.raw_path / "streams.xdf"), synchronize_clocks=True, dejitter_timestamps=False)
            ext = next(s for s in synced if s["info"]["name"][0] == "TestExternal")
            expected = remote_samples + true_offset(remote_samples)
            np.testing.assert_allclose(ext["time_stamps"], expected, rtol=0, atol=1e-3)

    def test_neon_offset_loop_retries_transient_none(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--neon-address", "127.0.0.1",
                                                  "--neon-offset-interval", "0.02"]))
            device = MagicMock()
            device.time_echo_port = 8081
            device.recording_start.return_value = "rec"
            good = MagicMock()
            good.roundtrip_duration_ms.measurements = [4.0, 5.0, 6.0, 7.0]
            good.time_offset_ms.measurements = [100.0, 100.5, 101.0, 102.0]
            calls = 0
            got_good = threading.Event()
            def estimate(**kwargs):
                nonlocal calls
                calls += 1
                if calls == 1:
                    return None  # transient Wi-Fi dropout must not permanently kill offset_loop
                got_good.set()
                return good
            device.estimate_time_offset.side_effect = estimate
            device.receive_gaze_datum.return_value = None
            def receive_scene(**kwargs):
                if got_good.wait(2.0):
                    session.stop.set()
                return None
            device.receive_scene_video_frame.side_effect = receive_scene
            with patch("pupil_labs.realtime_api.simple.Device", return_value=device):
                try:
                    app.neon_worker(session)
                finally:
                    session.close()
            streams = read_streams(session.raw_path / "streams.xdf")
            self.assertGreaterEqual(len(streams["Neon_ClockOffset"]["time_stamps"]), 1)

    def test_gopro_node_conflict_stop_failure_retries_without_killing_worker(self):
        with tempfile.TemporaryDirectory() as folder:
            session = app.Session(app.parse_args(["--out-dir", folder, "--no-combined-video"]))
            session.manifest["gopro_nodes"] = []
            session.args.node_preview_port = 8554
            client = MagicMock()
            client.start.side_effect = [app.NodeConflict("old session"), app.NodeConflict("old session"),
                                        {"recording": {"recording_id": "new_rec"}, "camera": {}, "lsl": False}]
            client.stop.side_effect = [ConnectionError("Wi-Fi blip"), {"session": "old"}, {"complete": True}]
            capture = MagicMock()
            capture.isOpened.side_effect = lambda: (session.stop.set(), False)[1]
            with patch.object(app, "NodeClient", return_value=client), \
                    patch("cv2.VideoCapture", return_value=capture), \
                    patch.object(session, "spawn"), \
                    patch.object(session.stop, "wait", return_value=False):
                try:
                    app.gopro_node_worker(session, {"name": "cam1", "address": "127.0.0.1", "port": 8000}, 0)
                finally:
                    session.close()
            self.assertEqual(client.start.call_count, 3)
            self.assertEqual(session.manifest["gopro_nodes"][0]["recording_id"], "new_rec")

    def test_nodes_config_parses_led_roi_and_blink_nodes_triggers_all_active_nodes(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = Path(folder) / "nodes.json"
            cfg.write_text(json.dumps({"nodes": [
                {"name": "cam1", "address": "192.168.50.11", "led_roi": [4, 4, 20, 20], "neon_reference": True},
                {"name": "cam2", "address": "192.168.50.12"},
            ]}))
            args = app.parse_args(["--gopro-nodes", str(cfg), "--out-dir", folder, "--no-combined-video"])
            self.assertEqual(args.node_list[0]["led_roi"], [4, 4, 20, 20])
            self.assertTrue(args.node_list[0]["neon_reference"])
            session = app.Session(args)
            session.manifest["gopro_nodes"] = [
                {"slot": "GoPro_1", "node": "cam1", "address": "127.0.0.1", "port": 8001, "recording_id": "r1"},
                {"slot": "GoPro_2", "node": "cam2", "address": "127.0.0.1", "port": 8002, "recording_id": "r2"},
            ]
            blinked = []
            done = threading.Event()
            def fake_blink(self_client, reason="manual"):
                blinked.append((self_client.port, reason))
                if len(blinked) == 2:
                    done.set()
                return {"burst": f"b_{self_client.port}", "trigger": reason}
            try:
                with patch.object(app.NodeClient, "blink", fake_blink):
                    session.blink_nodes(reason="lab_check")
                    self.assertTrue(done.wait(3.0))
            finally:
                session.close()
            self.assertEqual(sorted(blinked), [(8001, "lab_check"), (8002, "lab_check")])
            events = read_streams(session.raw_path / "streams.xdf")["Session_Events"]["time_series"]
            self.assertIn(["LED_SYNC_TRIGGER lab_check"], events)


if __name__ == "__main__":
    unittest.main()
