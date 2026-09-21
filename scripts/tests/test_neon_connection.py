import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from neon_connection import connection_settings, connect_neon
from check_neon_connection import check_connection
from record_session import parse_args


class NeonConnectionTests(unittest.TestCase):
    def test_saved_address_used_by_recorder_and_cli_overrides(self):
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "connection.json"
            config.write_text(json.dumps({"neon_address": "192.168.50.20", "neon_port": 8081}))
            args = parse_args(["--network-config", str(config)])
            self.assertEqual((args.neon_address, args.neon_port), ("192.168.50.20", 8081))
            args = parse_args(["--network-config", str(config), "--neon-address", "auto",
                               "--neon-port", "8080"])
            self.assertEqual((args.neon_address, args.neon_port), (None, 8080))

    def test_invalid_config_is_actionable(self):
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "settings.json"
            with self.assertRaisesRegex(ValueError, "does not exist"):
                connection_settings(config)
            for contents in ('[]', '{', '{"neon_adress": "192.168.50.20"}',
                             '{"neon_port": true}', '{"neon_port": 65536}',
                             '{"neon_address": "http://192.168.50.20"}'):
                config.write_text(contents)
                with self.subTest(contents=contents), self.assertRaises(ValueError):
                    connection_settings(config)

    def test_fixed_address_bypasses_discovery(self):
        with patch("pupil_labs.realtime_api.simple.Device") as device, \
                patch("pupil_labs.realtime_api.simple.discover_one_device") as discover:
            self.assertIs(connect_neon("192.168.50.20", 8080, 5), device.return_value)
            device.assert_called_once_with("192.168.50.20", 8080)
            discover.assert_not_called()

    def test_failed_discovery_explains_offline_addressing(self):
        with patch("pupil_labs.realtime_api.simple.discover_one_device", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "static addresses or a local DHCP router"):
                connect_neon(None, 8080, .1)

    def test_check_requires_both_feeds_and_never_starts_recording(self):
        for scene, gaze, expected in ((object(), object(), 0), (None, object(), 1),
                                      (object(), None, 1)):
            device = MagicMock()
            device.receive_scene_video_frame.return_value = scene
            device.receive_gaze_datum.return_value = gaze
            with patch("check_neon_connection.connect_neon", return_value=device), \
                    patch("check_neon_connection.time.monotonic", side_effect=[0, 0, 2]):
                self.assertEqual(check_connection(None, 8080, duration=1), expected)
            device.recording_start.assert_not_called()
            device.recording_stop_and_save.assert_not_called()
            device.close.assert_called_once()

    def test_check_closes_device_on_stream_error(self):
        device = MagicMock()
        device.receive_scene_video_frame.side_effect = RuntimeError("stream unavailable")
        with patch("check_neon_connection.connect_neon", return_value=device):
            with self.assertRaisesRegex(RuntimeError, "stream unavailable"):
                check_connection(None, 8080)
        device.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
