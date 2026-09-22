import json
import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

from calibrate_sync import auto_screen_roi, calibrate_session, detect_flash_matches
from combine_videos import combine_session
from sync_xdf import export_synced_xdf
from video_sync import add_anchor, corrected_timestamps
from xdf_writer import XdfWriter


class VideoSyncTests(unittest.TestCase):
    def test_manual_anchor_invalidates_automatic_accuracy_claims(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "camera.frames.csv").write_text("frame_index,lsl_timestamp\n0,10\n1,11\n2,12\n")
            manifest = {"finished": "test", "videos": [{"file": "camera.mp4", "frame_times": "camera.frames.csv", "frames": 3}],
                        "sync_flashes": [{"burst": "later", "phase": "ON_1", "lsl_timestamp": 13}]}
            (root / "session.json").write_text(json.dumps(manifest))
            entry = {"model": "constant", "anchors": [{"frame_index": 0, "reference_lsl": 10},
                     {"frame_index": 1, "reference_lsl": 11}], "validation": {"residual_ms": 0}}
            calibration = {"videos": {"camera.mp4": entry}, "validation": {"third_flash_cross_camera_spread_ms": 0}}
            (root / "sync_calibration.json").write_text(json.dumps(calibration))
            path = add_anchor(root, "camera.mp4", 2, "later", "ON_1")
            updated = json.loads(path.read_text())
            self.assertNotIn("validation", updated)
            self.assertNotIn("validation", updated["videos"]["camera.mp4"])
            self.assertEqual(updated["videos"]["camera.mp4"]["model"], "piecewise")
            stamps, _ = corrected_timestamps(root, "camera.mp4", [10, 11, 12])
            np.testing.assert_allclose(stamps, [10, 11, 13])

    def test_invalid_manual_anchor_does_not_modify_calibration(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "camera.frames.csv").write_text("frame_index,lsl_timestamp\n0,10\n1,11\n2,12\n")
            (root / "session.json").write_text(json.dumps({"finished": "test", "videos": [
                {"file": "camera.mp4", "frame_times": "camera.frames.csv", "frames": 3}],
                "sync_flashes": [{"burst": "bad", "phase": "ON_1", "lsl_timestamp": 9}]}))
            path = root / "sync_calibration.json"
            path.write_text(json.dumps({"videos": {"camera.mp4": {"anchors": [
                {"frame_index": 0, "reference_lsl": 10}]}}}))
            original = path.read_bytes()
            with self.assertRaisesRegex(ValueError, "increasing"):
                add_anchor(root, "camera.mp4", 2, "bad", "ON_1")
            self.assertEqual(path.read_bytes(), original)

    def test_interpolated_flash_edges_recover_fractional_frame_delay(self):
        clock = np.arange(150)/30
        refs = np.array([1.01, 1.54, 2.07])
        brightness = np.full(len(clock), 20.)
        for stamp in refs+.307:
            brightness += 210*np.clip((clock-stamp)*15+.5, 0, 1)*np.clip((stamp+.2-clock)*15+.5, 0, 1)
        arrival = clock+.1+.008*np.sin(clock*3)
        _, correction, error = detect_flash_matches(arrival, brightness, refs, reference_off=refs+.2,
                                                    interpolate=True, observation_times=clock)
        self.assertAlmostEqual(correction, -.307, places=8)
        self.assertAlmostEqual(error, 0, places=8)

    def test_source_clock_correction_removes_arrival_jitter_and_supports_overlay(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            arrival = np.array([10.5,10.64,10.67,10.85])
            for name in ("Neon_Scene", "Neon_Scene_Gaze"):
                with (root/(name+".frames.csv")).open("w", newline="") as file:
                    rows = csv.writer(file)
                    rows.writerow(["frame_index", "lsl_timestamp", "source_unix_seconds"])
                    rows.writerows((i,t,1000+i*.1) for i,t in enumerate(arrival))
            entry = {"model": "constant", "clock": "source_unix_seconds", "source_origin": 1000., "lsl_origin": 10.5,
                     "anchors": [{"frame_index": i, "fraction": .5, "reference_lsl": 10+(i-.5)*.1} for i in (1,3)]}
            (root/"sync_calibration.json").write_text(json.dumps({"videos": {"Neon_Scene.mp4": entry}}))
            for filename in ("Neon_Scene.mp4", "Neon_Scene_Gaze.mp4"):
                result, report = corrected_timestamps(root, filename, arrival)
                np.testing.assert_allclose(result, 10+np.arange(4)*.1, rtol=0, atol=1e-10)
                self.assertEqual(report["clock"], "source_unix_seconds")
            entry["anchors"][0]["fraction"] = 1.5
            (root/"sync_calibration.json").write_text(json.dumps({"videos": {"Neon_Scene.mp4": entry}}))
            with self.assertRaisesRegex(ValueError, "Invalid interpolated"):
                corrected_timestamps(root, "Neon_Scene.mp4", arrival)

    def test_calibration_and_mosaic_align_delayed_camera_images_within_one_frame(self):
        self.check_calibration_layout(False)

    def test_calibration_and_exports_work_from_raw_layout(self):
        self.check_calibration_layout(True)

    def check_calibration_layout(self, organized):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            times = 100 + np.arange(150)/30
            references = [101.,101.5,102.]
            videos = []
            for name, delay in [("GoPro_1",.3),("GoPro_2",.5),("Neon_Scene",.7)]:
                path = root / (name+".mp4")
                writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 30, (64,48))
                self.assertTrue(writer.isOpened())
                try:
                    for stamp in times:
                        white = (any(reference+delay <= stamp < reference+delay+.2 for reference in references)
                                 or stamp >= references[-1]+delay+.5)
                        writer.write(np.full((48,64,3), 230 if white else 20, np.uint8))
                finally:
                    writer.release()
                with path.with_suffix(".frames.csv").open("w", newline="") as file:
                    rows = csv.writer(file)
                    rows.writerow(["frame_index", "lsl_timestamp", "source_unix_seconds"])
                    rows.writerows((i,t,"") for i,t in enumerate(times))
                videos.append({"name":name,"file":path.name,"frame_times":path.with_suffix(".frames.csv").name,
                               "frames":150,"fps":30})
            manifest = {"finished":"test", "videos":videos, "sync_flashes":[
                {"burst":"test_burst", "phase":f"{phase}_{i+1}", "lsl_timestamp":stamp+delta, "recording_title":"preview"}
                for i,stamp in enumerate(references) for phase,delta in [("ON",0),("OFF",.2)]]}
            # An interrupted earlier attempt must not hide the later complete burst.
            manifest["sync_flashes"].insert(0, {"burst": "cancelled", "phase": "ON_1",
                "lsl_timestamp": 100.5, "recording_title": "preview"})
            (root/"session.json").write_text(json.dumps(manifest))
            with XdfWriter(root/"streams.xdf") as writer:
                for video in videos:
                    xml = (f"<info><name>{video['name']}_Frames</name><type>VideoFrameClock</type>"
                           "<channel_count>2</channel_count><nominal_srate>0</nominal_srate>"
                           "<channel_format>double64</channel_format></info>")
                    sid = writer.add_stream(xml, "double64", 2)
                    writer.write_clock_offset(sid, times[0], 0)
                    writer.write_samples(sid, times, np.column_stack([np.arange(150), np.full(150, np.nan)]))
            if organized:
                from session_layout import organize_session
                organize_session(root)
            with patch("cv2.selectROI", side_effect=AssertionError("Automatic calibration must not open a dialog")):
                calibrate_session(root, automatic=True)
            exported = export_synced_xdf(root)
            self.assertEqual(exported.parent, root.resolve())
            self.assertTrue(exported.exists())
            if organized:
                self.assertTrue((root/'sync_diagnostics/sync_calibration.json').exists())
                self.assertFalse((root/'streams.xdf').exists())
            result = combine_session(root, width=320, height=240, require_calibration=True)
            self.assertEqual(result["uncalibrated_videos"], [])
            capture = cv2.VideoCapture(str(root/result["file"]))
            first_white = [None,None,None]
            index = 0
            try:
                while True:
                    ok, frame = capture.read()
                    if not ok:
                        break
                    for slot, (x,y) in enumerate([(80,75),(240,75),(80,195)]):
                        if first_white[slot] is None and frame[y,x].mean() > 180:
                            first_white[slot] = index
                    index += 1
            finally:
                capture.release()
            self.assertTrue(all(i is not None for i in first_white))
            self.assertLessEqual(max(first_white)-min(first_white), 1)

    def test_automatic_detection_rejects_competing_regions_and_missing_flashes(self):
        times = np.arange(210)/30
        references = np.array([1., 1.5, 2.])
        background_value = 230

        class Capture:
            def set(self, *args):
                self.index = 0

            def read(self):
                stamp = times[self.index]
                self.index += 1
                frame = np.full((216, 384, 3), 20, np.uint8)
                if not missing:
                    for left, delay in [(0, .3), (192, 2.3)]:
                        if any(ref+delay <= stamp < ref+delay+.2 for ref in references):
                            frame[:, left:left+192] = 230 if left == 0 else background_value
                return True, frame

        for missing, message in [(False, "competing flash times"), (True, "No unambiguous")]:
            with self.assertRaisesRegex(ValueError, message):
                auto_screen_roi(Capture(), np.arange(len(times)), times, references, references+.2, 30, 10)
        # Weak delayed exposure changes elsewhere must not veto the clear screen.
        missing = False
        background_value = 55
        x, _, w, _ = auto_screen_roi(Capture(), np.arange(len(times)), times, references, references+.2, 30, 10)
        self.assertLessEqual(x+w, 192)

    def test_screen_flash_detection_measures_delay_and_checks_third_pulse(self):
        times = np.arange(300)/30
        references = np.array([1., 1.5, 2.])
        brightness = np.full(len(times), 20.)
        for reference in references:
            brightness[(times >= reference+.3) & (times < reference+.5)] = 230
        indices, offset, error = detect_flash_matches(times, brightness, references)
        np.testing.assert_allclose(times[indices], references+.3, atol=1e-8)
        self.assertAlmostEqual(offset, -.3)
        self.assertLess(abs(error), 1e-8)

    def test_screen_flash_detection_rejects_delay_change_over_one_frame(self):
        times = np.arange(300)/30
        references = np.array([1.,1.5,2.])
        brightness = np.full(len(times), 20.)
        for reference, delay in zip(references, [.3,.3,.4]):
            brightness[(times >= reference+delay) & (times < reference+delay+.2)] = 230
        with self.assertRaisesRegex(ValueError, "exceeds one frame"):
            detect_flash_matches(times, brightness, references)

    def test_preview_restoration_is_not_a_fourth_flash(self):
        times = np.arange(360)/30
        references = np.array([1., 1.8, 2.6])
        brightness = np.full(len(times), 20.)
        for stamp in references + .3:
            brightness[(times >= stamp) & (times < stamp+.4)] = 230
        # The original bug: three pulses followed by a permanently bright UI.
        brightness[times >= 3.7] = 230
        with self.assertRaisesRegex(ValueError, "More than one"):
            detect_flash_matches(times, brightness, references)
        indices, offset, error = detect_flash_matches(times, brightness, references,
                                                      reference_off=references+.4)
        np.testing.assert_allclose(times[indices], references+.3)
        self.assertAlmostEqual(offset, -.3)
        self.assertLess(abs(error), 1e-8)

    def test_only_one_candidate_within_one_frame_is_not_ambiguous(self):
        times = np.arange(360)/30
        references = np.array([1., 1.5, 2.])
        brightness = np.full(len(times), 20.)
        for stamp in [1.3, 1.8, 2.3, 4., 4.5, 5.1]:
            brightness[(times >= stamp) & (times < stamp+.2)] = 230
        indices, _, _ = detect_flash_matches(times, brightness, references)
        np.testing.assert_allclose(times[indices], references+.3)

    def test_two_complete_matching_bursts_remain_ambiguous(self):
        times = np.arange(360)/30
        references = np.array([1., 1.5, 2.])
        brightness = np.full(len(times), 20.)
        for stamp in [1.3, 1.8, 2.3, 4., 4.5, 5.]:
            brightness[(times >= stamp) & (times < stamp+.2)] = 230
        with self.assertRaisesRegex(ValueError, "More than one"):
            detect_flash_matches(times, brightness, references, reference_off=references+.2)

    def test_corrections_preserve_raw_times_and_neon_overlay_uses_same_mapping(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            stamps = np.array([10.,11.,12.,13.])
            raw, report = corrected_timestamps(root, "Neon_Scene_Gaze.mp4", stamps)
            self.assertEqual(report["mode"], "arrival_time_only")
            np.testing.assert_array_equal(raw, stamps)
            data = {"videos": {"Neon_Scene.mp4": {"model": "constant", "anchors": [
                {"frame_index": 0, "reference_lsl": 9.7}, {"frame_index": 2, "reference_lsl": 11.7}]}}}
            (root / "sync_calibration.json").write_text(json.dumps(data))
            corrected, report = corrected_timestamps(root, "Neon_Scene_Gaze.mp4", stamps)
            np.testing.assert_allclose(corrected, stamps-.3)
            self.assertEqual(report["mode"], "measured_flash_correction")
            np.testing.assert_array_equal(stamps, [10,11,12,13])
            data["videos"]["Neon_Scene.mp4"]["anchors"][1]["frame_index"] = 99
            (root / "sync_calibration.json").write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "outside source video"):
                corrected_timestamps(root, "Neon_Scene_Gaze.mp4", stamps)


if __name__ == "__main__":
    unittest.main()
