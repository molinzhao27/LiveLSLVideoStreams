import csv
import json
import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

from combine_videos import combine_session
from lsl_video_panel import LslPanel, Signal, pc_timestamps
from xdf_writer import XdfWriter


class LslPanelTests(unittest.TestCase):
    def fixture(self, root):
        video = {"name": "Neon_Scene", "file": "Neon_Scene.mp4", "frames": 4,
                 "frame_times": "Neon_Scene.frames.csv", "fps": 10}
        manifest = {"finished": "test", "videos": [video]}
        writer = cv2.VideoWriter(str(root/video["file"]), cv2.VideoWriter_fourcc(*"mp4v"), 10, (64,48))
        self.assertTrue(writer.isOpened())
        for _ in range(4):
            writer.write(np.full((48,64,3), (0,0,240), np.uint8))
        writer.release()
        with (root/video["frame_times"]).open("w", newline="") as file:
            rows = csv.writer(file)
            rows.writerow(["frame_index", "lsl_timestamp", "source_unix_seconds"])
            rows.writerows((i, 110.4+i*.1, 1000+i*.1) for i in range(4))
        (root/"session.json").write_text(json.dumps(manifest))
        (root/"sync_calibration.json").write_text(json.dumps({"videos": {video["file"]: {
            "model": "constant", "anchors": [{"frame_index": i, "reference_lsl": 110+i*.1} for i in (0,2)]}}}))
        with XdfWriter(root/"streams.xdf") as xdf:
            def add(name, kind, labels, times, values, clock_time=110., offset=0.):
                channels = ''.join(f"<channel><label>{label}</label></channel>" for label in labels)
                xml = (f"<info><name>{name}</name><type>{kind}</type><channel_count>{len(labels)}</channel_count>"
                       "<channel_format>double64</channel_format><nominal_srate>0</nominal_srate>"
                       f"<desc><channels>{channels}</channels></desc></info>")
                sid = xdf.add_stream(xml, "double64", len(labels))
                xdf.write_clock_offset(sid, clock_time, offset)
                xdf.write_samples(sid, times, values)
            add("EEGRaw", "EEG", ["C1", "C2"], 10+np.arange(31)*.01,
                np.column_stack([np.sin(np.arange(31)), np.cos(np.arange(31))]), offset=100.)
            add("Accelerometer", "Acc", ["X", "Y", "Z"], 110+np.arange(16)*.02,
                np.column_stack([np.arange(16)*.01]*3))
            # Gaze arrives 900 ms late but retains its original phone timestamps.
            add("Neon_Gaze", "Gaze", ["gaze_x", "gaze_y", "worn", "source_unix_seconds"],
                110.9+np.arange(7)*.05, [[i, i*2, 0 if i == 4 else 1, 1000+i*.05] for i in range(7)])
            marker_xml = ("<info><name>Session_Events</name><type>Markers</type>"
                          "<channel_count>1</channel_count><channel_format>string</channel_format>"
                          "<nominal_srate>0</nominal_srate></info>")
            sid = xdf.add_stream(marker_xml, "string", 1)
            xdf.write_clock_offset(sid, 110., 100.)
            xdf.write_samples(sid, [10.05, 10.25], [["Stimulus On"], ["Response"]])
        return manifest

    def test_clock_offsets_use_sender_epoch_and_gaze_uses_scene_anchors(self):
        # Offset drift must be evaluated at sender times, not PC collection times.
        stream = {"time_stamps": np.array([10., 20.]), "clock_times": [110., 120.01], "clock_values": [100.,100.01]}
        times, _ = pc_timestamps(stream)
        np.testing.assert_allclose(times, [110., 120.01])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = self.fixture(root)
            original = (root/"streams.xdf").read_bytes()
            panel = LslPanel.load(root, manifest)
            self.assertEqual(set(panel.signals), {"EEG", "Accelerometer", "Gaze"})
            np.testing.assert_allclose(panel.marker_times, [110.05, 110.25])
            np.testing.assert_allclose(panel.signals["EEG"].times[:2], [110.,110.01])
            np.testing.assert_allclose(panel.signals["Gaze"].times, 110+np.arange(7)*.05)
            self.assertEqual(panel.signals["Gaze"].latest(110.205), -1)  # not worn
            self.assertEqual(panel.signals["Gaze"].latest(111.), -1)  # stale
            self.assertEqual(panel.signals["EEG"].latest(109.), -1)  # not started
            mapping = panel.mapping(110.155)
            self.assertEqual(mapping[1], 15)
            self.assertEqual(mapping[7], 3)
            for index in (2,5,8):
                self.assertLessEqual(mapping[index], 110.155)
            self.assertEqual(original, (root/"streams.xdf").read_bytes())

    def test_small_timestamp_overlaps_keep_original_sample_indices(self):
        stream = {"info": {"stream_id": 8, "name": ["EEGRaw"]}, "time_series": np.array([[10.],[20.],[30.]])}
        signal = Signal(stream, "EEG", np.array([10.,10.02,10.018]), "test")
        panel = LslPanel({"EEG": signal})
        self.assertEqual(panel.mapping(10.019)[1], 2)
        self.assertEqual(panel.mapping(10.021)[1], 1)
        self.assertEqual(signal.report()["samples_reordered_for_display"], 2)

    def test_gaze_display_uses_fractional_source_clock_anchors(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            manifest = self.fixture(root)
            entry = {"model": "constant", "clock": "source_unix_seconds", "source_origin": 1000., "lsl_origin": 110.4,
                     "anchors": [{"frame_index": i, "fraction": .5, "reference_lsl": 110+(i-.5)*.1} for i in (1,3)]}
            (root/"sync_calibration.json").write_text(json.dumps({"videos": {"Neon_Scene.mp4": entry}}))
            panel = LslPanel.load(root, manifest)
            np.testing.assert_allclose(panel.signals["Gaze"].times, 110+np.arange(7)*.05, rtol=0, atol=1e-10)

    def test_render_never_uses_future_samples(self):
        times = np.arange(101)/10
        stream = {"info": {"stream_id": 1, "name": ["EEG"]}, "time_series": np.sin(times)[:,None]}
        a = LslPanel({"EEG": Signal(stream, "EEG", times, "test")})
        before = a.render(640,480,5.,0.)
        stream["time_series"][times > 5] = 1e9
        b = LslPanel({"EEG": Signal(stream, "EEG", times, "test")})
        np.testing.assert_array_equal(before, b.render(640,480,5.,0.))

    def test_event_lines_enter_scroll_and_leave_the_history_window(self):
        panel = LslPanel({}, window=4., marker_times=[2.])
        # The marker appears at the right edge, moves left, then leaves the window,
        # including when no continuous signal was recorded in a band.
        for stamp, expected_x in ((1., None), (2., 515), (4., 312), (6., 110), (6.01, None)):
            with self.subTest(stamp=stamp):
                frame = panel.render(640, 480, stamp, 0.)
                red = np.all(frame == (0, 0, 255), axis=2)
                if expected_x is None:
                    self.assertFalse(red.any())
                else:
                    columns = np.flatnonzero(red.any(axis=0))
                    self.assertLessEqual(np.abs(columns-expected_x).max(), 1)
                    for y in (100, 300, 410):
                        self.assertTrue(red[y, expected_x])

    def test_combined_video_includes_panel_and_sample_mapping_with_opt_out(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.fixture(root)
            result = combine_session(root, fps=10, width=1280, height=480, require_calibration=True)
            self.assertEqual(result["feeds"], ["Neon_Scene", "LSL data"])
            self.assertEqual(result["lsl_panel"]["missing"], [])
            self.assertEqual(result["lsl_panel"]["event_marker_count"], 2)
            with (root/result["frame_times"]).open() as file:
                mapping = list(csv.DictReader(file))
            row = mapping[1]
            self.assertGreaterEqual(int(row["LSL_EEG_sample_index"]), 9)
            # Different clock arithmetic can place the boundary a fraction of a
            # nanosecond before the gaze sample; never advance into the future.
            self.assertIn(int(row["LSL_Gaze_sample_index"]), (1, 2))
            self.assertLessEqual(float(row["LSL_Gaze_sample_lsl_timestamp"]), float(row["lsl_timestamp"])+1e-9)
            capture = cv2.VideoCapture(str(root/result["file"]))
            capture.set(cv2.CAP_PROP_POS_FRAMES, 2)
            ok, frame = capture.read()
            capture.release()
            self.assertTrue(ok)
            self.assertGreater(frame[240,320,2], 200)
            self.assertGreater(np.std(frame[:,640:]), 10)
            chart = frame[:,640:].astype(int)
            red = (chart[:,:,2] > 150) & (chart[:,:,2]-chart[:,:,0] > 80) & (chart[:,:,2]-chart[:,:,1] > 80)
            self.assertGreater(np.count_nonzero(red), 100)
            no_panel = combine_session(root, fps=10, width=320, height=240, include_lsl=False)
            self.assertEqual(no_panel["feeds"], ["Neon_Scene"])
            self.assertIsNone(no_panel["lsl_panel"])


if __name__ == "__main__":
    unittest.main()
