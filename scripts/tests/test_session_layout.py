import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from session_layout import (PACKAGE_ROOT, calibration_path, manifest_path,
                            organize_session, raw_file)
from neon_connection import DEFAULT_CONFIG
from record_session import parse_args


class SessionLayoutTests(unittest.TestCase):
    def fixture(self, root):
        files = {"session.json": b'{"finished":"test"}', "streams.xdf": b"XDF:test",
                 "Neon_Scene.mp4": b"video", "Neon_Scene.frames.csv": b"frame_index\n0\n",
                 "sync_calibration.json": b'{"videos":{}}', "combined.mp4": b"combined",
                 "combined_2.frames.csv": b"mapping", "sync_streams.xdf": b"synced",
                 "sync_streams.json": b"report"}
        for name, content in files.items():
            (root/name).write_bytes(content)
        return files

    def test_organize_preserves_all_files_and_exports_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            files = self.fixture(root)
            self.assertEqual(manifest_path(root), root/"session.json")
            organize_session(root)
            for name, content in files.items():
                path = (root/name if name.startswith(("combined", "sync_streams")) else
                        calibration_path(root) if name == "sync_calibration.json" else raw_file(root, name))
                self.assertEqual(path.read_bytes(), content)
            self.assertEqual(manifest_path(root), root/"raw/session.json")
            self.assertEqual(calibration_path(root), root/"sync_diagnostics/sync_calibration.json")
            self.assertEqual(raw_file(root/"raw", "streams.xdf"), root/"raw/streams.xdf")
            self.assertEqual(organize_session(root), [])

    def test_organize_rejects_active_sessions_and_collisions_before_moving(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.fixture(root)
            (root/"session.json").write_text('{}')
            with self.assertRaisesRegex(ValueError, "Stop recording"):
                organize_session(root)
            self.assertFalse((root/"raw").exists())
            (root/"session.json").write_text('{"finished":"test"}')
            (root/"raw").mkdir()
            (root/"raw/streams.xdf").write_bytes(b"keep me")
            with self.assertRaises(FileExistsError):
                organize_session(root)
            self.assertTrue((root/"Neon_Scene.mp4").exists())
            self.assertEqual((root/"raw/streams.xdf").read_bytes(), b"keep me")

    def test_organize_rolls_back_on_failed_move(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            files = self.fixture(root)
            rename = Path.rename
            calls = 0
            def fail_second(source, destination):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise PermissionError("locked file")
                return rename(source, destination)
            with patch.object(Path, "rename", fail_second), self.assertRaises(PermissionError):
                organize_session(root)
            for name, content in files.items():
                self.assertEqual((root/name).read_bytes(), content)
            self.assertEqual(manifest_path(root), root/"session.json")

    def test_defaults_stay_at_package_root_after_script_move(self):
        self.assertEqual(parse_args([]).out_dir, PACKAGE_ROOT/"recordings")
        self.assertEqual(DEFAULT_CONFIG, PACKAGE_ROOT/"neon_connection.json")

    def test_organized_source_clock_and_lsl_panel_match_legacy(self):
        from tests.test_lsl_video_panel import LslPanelTests
        from lsl_video_panel import LslPanel
        from video_sync import corrected_timestamps
        from combine_videos import combine_session
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = LslPanelTests().fixture(root)
            entry = {"model": "constant", "clock": "source_unix_seconds", "source_origin": 1000.,
                     "lsl_origin": 110.4, "anchors": [{"frame_index": i, "fraction": .5,
                     "reference_lsl": 110+(i-.5)*.1} for i in (1,3)]}
            calibration_path(root).write_text(json.dumps({"videos": {"Neon_Scene.mp4": entry}}))
            before = LslPanel.load(root, manifest)
            organize_session(root)
            after = LslPanel.load(root, manifest)
            for kind in before.signals:
                np.testing.assert_array_equal(before.signals[kind].times, after.signals[kind].times)
            times, _ = corrected_timestamps(root, "Neon_Scene.mp4", 110.4+np.arange(4)*.1)
            np.testing.assert_allclose(times, 110+np.arange(4)*.1)
            result = combine_session(root, width=320, height=240, require_calibration=True)
            self.assertTrue((root/result["file"]).exists())
            self.assertEqual(result["lsl_panel"]["file"], "raw/streams.xdf")
            self.assertFalse((root/"session.json").exists())


if __name__ == "__main__":
    unittest.main()
