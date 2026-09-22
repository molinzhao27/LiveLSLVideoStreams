import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import cv2
import numpy as np

from combine_videos import TimedClip, combine_session, grid_shape


class CombinedVideoTests(unittest.TestCase):
    def clip(self, root, name, stamps, color, slot=None, title=None):
        path = root / (name + ".mp4")
        writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 10, (64, 48))
        self.assertTrue(writer.isOpened())
        try:
            for _ in stamps:
                writer.write(np.full((48, 64, 3), color, np.uint8))
        finally:
            writer.release()
        with path.with_suffix(".frames.csv").open("w", newline="") as file:
            rows = csv.writer(file)
            rows.writerow(["frame_index", "lsl_timestamp", "source_unix_seconds"])
            rows.writerows((i,t,"") for i,t in enumerate(stamps))
        return {"name": name, "file": path.name, "frame_times": path.with_suffix(".frames.csv").name,
                "frames": len(stamps), "fps": 10, "camera_slot": slot, "recording_title": title}

    def test_grid_adapts_to_any_feed_count(self):
        self.assertEqual([grid_shape(n) for n in (1,2,3,4,5,6,7,9,10)],
                         [(1,1),(1,2),(2,2),(2,2),(2,3),(2,3),(3,3),(3,3),(3,4)])

    def test_rejects_missing_or_reordered_frame_csv_rows_before_export(self):
        for defect in ("count", "index", "duplicate_timestamp"):
            with self.subTest(defect=defect), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                video = self.clip(root, "Neon_Scene", [10, 10.1, 10.2], (0, 0, 255))
                csv_path = root / video["frame_times"]
                with csv_path.open() as file:
                    rows = list(csv.reader(file))
                if defect == "count":
                    rows.pop()
                elif defect == "index":
                    rows[2][0] = "2"
                else:
                    rows[2][1] = rows[1][1]
                with csv_path.open("w", newline="") as file:
                    csv.writer(file).writerows(rows)
                (root / "session.json").write_text(json.dumps({"finished": "test", "videos": [video]}))
                with self.assertRaisesRegex(ValueError, "frame|timestamp"):
                    combine_session(root, fps=10, width=320, height=240, include_lsl=False)
                self.assertFalse(list(root.glob("combined*")))

    def test_aligned_exports_preserve_previous_outputs_and_cleanup_failure(self):
        from record_session import align_gopro_video
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            video = self.clip(root, "GoPro_1", [10, 10.1], (0, 0, 255))
            path, times = root / video["file"], root / video["frame_times"]
            first = align_gopro_video(path, times, 10, 10.2, 10)
            saved = {name: (root / first[name]).read_bytes() for name in ("file", "frame_times")}
            second = align_gopro_video(path, times, 10, 10.2, 10)
            self.assertNotEqual(first["file"], second["file"])
            for name, content in saved.items():
                self.assertEqual((root / first[name]).read_bytes(), content)
            existing = set(root.iterdir())
            capture = MagicMock()
            capture.read.side_effect = [(True, np.zeros((48, 64, 3), np.uint8)), (False, None)]
            with patch("cv2.VideoCapture", return_value=capture):
                with self.assertRaisesRegex(RuntimeError, "fewer frames"):
                    align_gopro_video(path, times, 10, 10.2, 10)
            self.assertEqual(set(root.iterdir()), existing)

    def test_failed_decode_leaves_no_export_and_retry_uses_original_name(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            video = self.clip(root, "Neon_Scene", [10, 10.1], (0, 0, 255))
            manifest_file = root / "session.json"
            manifest_file.write_text(json.dumps({"finished": "test", "videos": [video]}))
            original_manifest = manifest_file.read_bytes()
            original_at = TimedClip.at

            def fail_second_frame(clip, stamp):
                self.assertFalse((root / "combined.mp4").exists())
                self.assertFalse((root / "combined.frames.csv").exists())
                if clip.index >= 0:
                    raise RuntimeError("decode failed")
                return original_at(clip, stamp)

            with patch.object(TimedClip, "at", fail_second_frame):
                with self.assertRaisesRegex(RuntimeError, "decode failed"):
                    combine_session(root, fps=10, width=320, height=240, include_lsl=False)
            self.assertFalse(list(root.glob("combined*")))
            self.assertFalse(list(root.glob(".combined_*")))
            self.assertEqual(manifest_file.read_bytes(), original_manifest)
            result = combine_session(root, fps=10, width=320, height=240, include_lsl=False)
            self.assertEqual(result["file"], "combined.mp4")
            self.assertTrue((root / result["frame_times"]).exists())

    def test_failed_video_rename_removes_published_csv(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            video = self.clip(root, "Neon_Scene", [10], (0, 0, 255))
            manifest_file = root / "session.json"
            manifest_file.write_text(json.dumps({"finished": "test", "videos": [video]}))
            original_manifest = manifest_file.read_bytes()
            original_rename = Path.rename

            def rename(path, target):
                if Path(target).name == "combined.mp4":
                    self.assertTrue((root / "combined.frames.csv").exists())
                    raise OSError("rename failed")
                return original_rename(path, target)

            with patch.object(Path, "rename", rename):
                with self.assertRaisesRegex(OSError, "rename failed"):
                    combine_session(root, fps=10, width=320, height=240, include_lsl=False)
            self.assertFalse(list(root.glob("combined*")))
            self.assertFalse(list(root.glob(".combined_*")))
            self.assertEqual(manifest_file.read_bytes(), original_manifest)

    def test_failed_manifest_publication_preserves_previous_export_and_allows_retry(self):
        for operation in ("write_text", "replace"):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                video = self.clip(root, "Neon_Scene", [10], (0, 0, 255))
                manifest_file = root / "session.json"
                manifest_file.write_text(json.dumps({"finished": "test", "videos": [video]}))
                combine_session(root, fps=10, width=320, height=240, include_lsl=False)
                before = {path: path.read_bytes() for path in root.iterdir() if path.is_file()}
                original = getattr(Path, operation)

                def fail_manifest(path, *args, **kwargs):
                    if path.name == "session.json" and path.parent.name.startswith(".combined_"):
                        raise OSError("manifest publication failed")
                    return original(path, *args, **kwargs)

                with patch.object(Path, operation, fail_manifest):
                    with self.assertRaisesRegex(OSError, "manifest publication failed"):
                        combine_session(root, fps=10, width=320, height=240, include_lsl=False)
                self.assertEqual(set(root.iterdir()), set(before))
                for path, content in before.items():
                    self.assertEqual(path.read_bytes(), content)
                result = combine_session(root, fps=10, width=320, height=240, include_lsl=False)
                self.assertEqual(result["file"], "combined_2.mp4")

    def test_encoder_close_failure_still_releases_all_decoders(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            videos = [self.clip(root, name, [10], (0, 0, 255)) for name in ("GoPro_1", "Neon_Scene")]
            (root / "session.json").write_text(json.dumps({"finished": "test", "videos": videos}))
            writer = MagicMock()
            writer.isOpened.return_value = True
            writer.release.side_effect = OSError("encoder close failed")
            closed = []
            original = TimedClip.close

            def close(clip):
                closed.append(clip.path.name)
                original(clip)

            with patch("cv2.VideoWriter", return_value=writer), patch.object(TimedClip, "close", close):
                with self.assertRaisesRegex(OSError, "encoder close failed"):
                    combine_session(root, fps=10, width=320, height=240, include_lsl=False)
            self.assertEqual(set(closed), {v["file"] for v in videos})
            self.assertFalse(list(root.glob("combined*")))
            self.assertFalse(list(root.glob(".combined_*")))

    def test_neon_and_gopro_align_with_gaps_and_overlay_is_not_duplicated(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            videos = [
                self.clip(root, "GoPro_first", [10,10.1], (0,0,255), "GoPro_1", "first"),
                self.clip(root, "GoPro_second", [10.4,10.5], (255,0,0), "GoPro_1", "second"),
                self.clip(root, "Neon_Scene", [10.1,10.3,10.5], (255,255,255)),
                self.clip(root, "Neon_Scene_Gaze", [10.1,10.3,10.5], (0,255,0)),
            ]
            # Empty/unconnected camera must not reserve a tile or require a file.
            videos.append({"name": "GoPro_4", "frames": 0})
            manifest = {"finished": "test", "videos": videos, "gopro_recordings": [
                {"title": "first", "start_lsl": 10, "stop_lsl": 10.2},
                {"title": "second", "start_lsl": 10.4, "stop_lsl": 10.6}]}
            (root / "session.json").write_text(json.dumps(manifest))
            result = combine_session(root, fps=10, width=320, height=240)
            self.assertEqual(result["feeds"], ["GoPro_1", "Neon scene + gaze"])
            with self.assertRaisesRegex(ValueError, "Missing measured calibration"):
                combine_session(root, fps=10, width=320, height=240, require_calibration=True)
            self.assertEqual((result["rows"],result["columns"]), (1,2))
            with (root / result["frame_times"]).open() as file:
                mapping = list(csv.DictReader(file))
            self.assertEqual(mapping[0]["Neon scene + gaze_frame_index"], "-1")
            self.assertEqual(mapping[1]["Neon scene + gaze_frame_index"], "0")
            self.assertEqual(mapping[2]["Neon scene + gaze_frame_index"], "0")
            self.assertEqual(mapping[2]["GoPro_1_frame_index"], "-1")
            self.assertEqual(mapping[4]["GoPro_1_file"], "GoPro_second.mp4")
            capture = cv2.VideoCapture(str(root / result["file"]))
            try:
                decoded = []
                while True:
                    ok, frame = capture.read()
                    if not ok:
                        break
                    decoded.append(frame)
            finally:
                capture.release()
            self.assertEqual(len(decoded), result["frames"])
            self.assertGreater(decoded[1][130,240,1], 200)  # Neon green tile, not raw white scene.
            self.assertLess(decoded[0][130,240].max(), 40)   # Neon has not started yet.
            self.assertLess(decoded[2][130,80].max(), 40)    # GoPro recording paused.
            self.assertGreater(decoded[4][130,80,0], 200)    # Same slot, second blue clip.
            original_bytes = (root / result["file"]).read_bytes()
            rerun = combine_session(root, fps=10, width=320, height=240)
            self.assertEqual(rerun["file"], "combined_2.mp4")
            self.assertEqual((root / result["file"]).read_bytes(), original_bytes)

    def test_five_feeds_use_six_cell_grid_and_empty_sessions_are_skipped(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = {"finished": "test", "videos": []}
            (root / "session.json").write_text(json.dumps(manifest))
            self.assertIsNone(combine_session(root))
            manifest["videos"] = [self.clip(root, f"GoPro_{i+1}", [20], (20*i,40,80)) for i in range(5)]
            (root / "session.json").write_text(json.dumps(manifest))
            result = combine_session(root, fps=10, width=384, height=256)
            self.assertEqual((result["rows"],result["columns"]), (2,3))
            self.assertEqual(len(result["feeds"]), 5)


if __name__ == "__main__":
    unittest.main()
