import csv
import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pyxdf

from sync_xdf import chunks, export_synced_xdf
from xdf_writer import XdfWriter


class SyncXdfTests(unittest.TestCase):
    def make_session(self, root):
        manifest = {"finished": "test", "videos": []}
        calibration = {"videos": {}}
        target = 100+np.arange(6)/30
        with XdfWriter(root/"streams.xdf") as writer:
            def stream(name, kind, stamps, values, fmt="double64", rate=0, offset=0):
                xml = (f"<info><name>{name}</name><type>{kind}</type><channel_count>{len(values[0])}</channel_count>"
                       f"<nominal_srate>{rate}</nominal_srate><channel_format>{fmt}</channel_format>"
                       f"<source_id>{name}</source_id><desc><custom>preserve me</custom></desc></info>")
                sid = writer.add_stream(xml, fmt, len(values[0]))
                writer.write_clock_offset(sid, 100, offset)
                writer.write_samples(sid, stamps[:2], values[:2])
                writer.write_samples(sid, stamps[2:], values[2:])
                return sid

            for name, delay in [("GoPro_1_clip", .5), ("Neon_Scene", .2), ("Neon_Scene_Gaze", .2)]:
                raw = target+delay
                values = np.column_stack([np.arange(6), np.full(6, np.nan if name.startswith("GoPro") else 1000.)])
                stream(name+"_Frames", "VideoFrameClock", raw, values)
                with (root/(name+".frames.csv")).open("w", newline="") as file:
                    rows = csv.writer(file)
                    rows.writerow(["frame_index", "lsl_timestamp", "source_unix_seconds"])
                    rows.writerows((i, t, "") for i, t in enumerate(raw))
                video = {"name": name, "file": name+".mp4", "frame_times": name+".frames.csv", "frames": 6, "fps": 30}
                if name.startswith("GoPro"):
                    video["camera_slot"] = "GoPro_1"
                manifest["videos"].append(video)
                if name != "Neon_Scene_Gaze":
                    calibration["videos"][video["file"]] = {"model": "constant", "anchors": [
                        {"frame_index": i, "reference_lsl": target[i]} for i in (1, 4)]}
            preview = np.concatenate([[target[0]+.5-.1], target+.5, [target[-1]+.5+.1]])
            stream("GoPro_1_StreamFrames", "VideoFrameClock", preview, np.arange(8).reshape(-1, 1))
            stream("EEGRaw", "EEG", target, np.arange(12).reshape(6, 2), "float32", 30, .012)
            stream("Neon_Gaze", "Gaze", target+.7, np.ones((6, 4)))
            stream("Events", "Markers", target, [[str(i)] for i in range(6)], "string", offset=4.)
            stream("GoPro_1_Status", "Status", target, np.ones((6, 2)))
        (root/"session.json").write_text(json.dumps(manifest))
        (root/"sync_calibration.json").write_text(json.dumps(calibration))
        return target

    def test_only_video_timestamps_change_and_all_other_chunks_are_identical(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = self.make_session(root)
            before = (root/"streams.xdf").read_bytes()
            output = export_synced_xdf(root)
            self.assertEqual(before, (root/"streams.xdf").read_bytes())
            raw, _ = pyxdf.load_xdf(str(root/"streams.xdf"), synchronize_clocks=False, dejitter_timestamps=False)
            synced, _ = pyxdf.load_xdf(str(output), synchronize_clocks=False, dejitter_timestamps=False)
            self.assertEqual(len(raw), len(synced))
            for old, new in zip(raw, synced):
                np.testing.assert_equal(old["time_series"], new["time_series"])
                if old["info"]["type"] == ["VideoFrameClock"]:
                    if old["info"]["name"] != ["GoPro_1_StreamFrames"]:
                        np.testing.assert_allclose(new["time_stamps"], target, rtol=0, atol=1e-12)
                    else:
                        np.testing.assert_allclose(new["time_stamps"], old["time_stamps"]-.5, rtol=0, atol=1e-12)
                    self.assertEqual(new["info"]["desc"][0]["custom"], ["preserve me"])
                    self.assertIn("video_sync_export", new["info"]["desc"][0])
                else:
                    np.testing.assert_array_equal(new["time_stamps"], old["time_stamps"])
                    self.assertEqual(new["clock_values"], old["clock_values"])
            modified = {1, 2, 3, 4}
            def unchanged(path):
                return [original for tag, content, original in chunks(path)
                        if tag not in (2, 3, 6) or struct.unpack_from("<I", content)[0] not in modified]
            self.assertEqual(unchanged(root/"streams.xdf"), unchanged(output))
            # Reader-side clock synchronization must not apply the video correction twice.
            reloaded, _ = pyxdf.load_xdf(str(output), dejitter_timestamps=False)
            for stream in reloaded[:3]:
                np.testing.assert_allclose(stream["time_stamps"], target, rtol=0, atol=1e-12)
            self.assertEqual(export_synced_xdf(root).name, "sync_streams_2.xdf")

    def test_videos_timed_after_recording_get_an_added_frame_clock(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = self.make_session(root)
            manifest = json.loads((root/"session.json").read_text())
            raw = target+.21
            with (root/"GoPro_2_n1.frames.csv").open("w", newline="") as file:
                rows = csv.writer(file)
                rows.writerow(["frame_index", "lsl_timestamp", "source_unix_seconds", "camera_pts_seconds"])
                rows.writerows((i, t, "", 10+i/30) for i, t in enumerate(raw))
            manifest["videos"].append({"name": "GoPro_2_n1", "file": "GoPro_2_n1.mp4", "frame_times": "GoPro_2_n1.frames.csv",
                                       "frames": 6, "fps": 30, "camera_slot": "GoPro_2", "frame_clock_in_xdf": False,
                                       "timing": {"clock_source": "test"}})
            (root/"session.json").write_text(json.dumps(manifest))
            calibration = json.loads((root/"sync_calibration.json").read_text())
            calibration["videos"]["GoPro_2_n1.mp4"] = {"model": "constant", "anchors": [
                {"frame_index": i, "reference_lsl": target[i]} for i in (1, 4)]}
            (root/"sync_calibration.json").write_text(json.dumps(calibration))
            before, _ = pyxdf.load_xdf(str(root/"streams.xdf"), synchronize_clocks=False, dejitter_timestamps=False)
            output = export_synced_xdf(root)
            synced, _ = pyxdf.load_xdf(str(output), synchronize_clocks=False, dejitter_timestamps=False)
            self.assertEqual(len(synced), len(before)+1)
            added = next(s for s in synced if s["info"]["name"] == ["GoPro_2_n1_Frames"])
            self.assertNotIn("float64", added["footer"]["info"]["measured_srate"][0])
            self.assertGreater(float(added["footer"]["info"]["measured_srate"][0]), 0)
            np.testing.assert_allclose(added["time_stamps"], target, rtol=0, atol=1e-9)
            np.testing.assert_allclose(added["time_series"][:, 0], np.arange(6))
            np.testing.assert_allclose(added["time_series"][:, 1], 10+np.arange(6)/30)
            np.testing.assert_allclose(added["time_series"][:, 2], raw)
            report = json.loads(output.with_suffix(".json").read_text())
            self.assertIn("added", next(s for s in report["streams"] if s["name"] == "GoPro_2_n1_Frames"))

    def test_missing_calibration_does_not_create_output(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.make_session(root)
            (root/"sync_calibration.json").write_text('{"videos": {}}')
            with self.assertRaisesRegex(ValueError, "Missing video calibration"):
                export_synced_xdf(root)
            self.assertFalse((root/"sync_streams.xdf").exists())

    def test_report_write_failure_does_not_publish_an_incomplete_export(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.make_session(root)
            with patch.object(Path, "write_text", side_effect=OSError("report disk full")):
                with self.assertRaisesRegex(OSError, "report disk full"):
                    export_synced_xdf(root)
            self.assertFalse(list(root.glob("sync_streams*")))
            self.assertFalse(list(root.glob(".sync_xdf_*")))
            self.assertEqual(export_synced_xdf(root).name, "sync_streams.xdf")

    def test_mismatched_frame_times_reject_export_and_remove_temporary(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.make_session(root)
            path = root/"GoPro_1_clip.frames.csv"
            with path.open() as file:
                rows = list(csv.reader(file))
            rows[2][1] = str(float(rows[2][1])+.001)
            with path.open("w", newline="") as file:
                csv.writer(file).writerows(rows)
            with self.assertRaisesRegex(ValueError, "do not match"):
                export_synced_xdf(root)
            self.assertFalse((root/"sync_streams.xdf").exists())
            self.assertEqual(list(root.glob(".sync_xdf_*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
