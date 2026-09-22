import threading
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

import gopro_lsl


class StandaloneGoProTests(unittest.TestCase):
    def test_main_waits_for_finalization_and_returns_failure(self):
        workers = []

        class FailedPublisher:
            def __init__(self, camera, *args):
                self.camera = camera
                self.error = "encoder failed"
                self.joined = False
                workers.append(self)

            def start(self):
                pass

            def join(self):
                self.joined = True

        with tempfile.TemporaryDirectory() as folder, \
                patch.object(gopro_lsl, "discover_usb_cameras", return_value=[MagicMock(label="TestCamera")]), \
                patch.object(gopro_lsl, "WebcamPublisher", FailedPublisher), \
                patch.object(gopro_lsl.time, "sleep", side_effect=KeyboardInterrupt):
            result = gopro_lsl.main(["--no-status", "--webcam", "--record-video", "--out-dir", folder])
        self.assertEqual(result, 1)
        self.assertTrue(workers[0].joined)

    def make_worker(self):
        camera = MagicMock(label="GoPro/test", base_url="http://camera", host_ip="127.0.0.1")
        camera.webcam_start_auto.return_value = {"port": 8554}
        camera.webcam_status.return_value = {}
        with patch.object(gopro_lsl, "_make_outlet", return_value=MagicMock()):
            worker = gopro_lsl.WebcamPublisher(camera, 8555, threading.Event(), Path("unused.mp4"), None)
        capture = MagicMock()
        capture.isOpened.return_value = True
        capture.grab.return_value = True

        def retrieve():
            worker.stop_event.set()
            return True, np.zeros((48, 64, 3), np.uint8)

        capture.retrieve.side_effect = retrieve
        return worker, capture

    def test_failed_encoder_does_not_publish_a_recorded_frame(self):
        worker, capture = self.make_worker()
        writer = MagicMock()
        writer.isOpened.return_value = False
        with patch("cv2.VideoCapture", return_value=capture), \
                patch("cv2.VideoWriter", return_value=writer), \
                patch.object(gopro_lsl, "udp_probe", return_value=(1, 128)), \
                patch.object(gopro_lsl.time, "sleep"):
            worker.run()
        self.assertIn("writer", worker.error or "")
        self.assertEqual(worker.n_frames, 0)
        worker.outlet.push_sample.assert_not_called()
        writer.release.assert_called_once()
        capture.release.assert_called_once()
        worker.camera.webcam_stop.assert_called_once()

    def test_decode_exception_is_reported_and_resources_are_released(self):
        worker, capture = self.make_worker()
        capture.retrieve.side_effect = RuntimeError("decoder failed")
        with patch("cv2.VideoCapture", return_value=capture), \
                patch.object(gopro_lsl, "udp_probe", return_value=(1, 128)), \
                patch.object(gopro_lsl.time, "sleep"):
            worker.run()
        self.assertIn("decoder failed", worker.error or "")
        self.assertFalse(worker.daemon)
        capture.release.assert_called_once()
        worker.camera.webcam_stop.assert_called_once()

    def test_capture_opens_immediately_with_bounded_reads(self):
        import cv2
        worker, capture = self.make_worker()
        writer = MagicMock()
        writer.isOpened.return_value = True
        with patch("cv2.VideoCapture", return_value=capture) as open_capture, \
                patch("cv2.VideoWriter", return_value=writer), \
                patch.object(gopro_lsl, "udp_probe") as probe, \
                patch.object(gopro_lsl.time, "sleep") as sleep:
            worker.run()
        self.assertIsNone(worker.error)
        self.assertEqual(worker.n_frames, 1)
        probe.assert_not_called()
        sleep.assert_not_called()
        self.assertIn("udp://@127.0.0.1:8554", open_capture.call_args.args[0])
        self.assertEqual(open_capture.call_args.args[2], [
            cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 10000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 3000])
