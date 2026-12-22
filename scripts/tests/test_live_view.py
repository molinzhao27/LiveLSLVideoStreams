import io
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

import matplotlib

matplotlib.use("Agg")
import numpy as np
import record_session as app
from live_view import CameraImage, LiveViewer, trace_envelope
from matplotlib.backends.backend_agg import FigureCanvasAgg
from pylsl import local_clock


class LiveViewerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.session = app.Session(app.parse_args([
            "--simulate", "--view", "--no-combined-video", "--out-dir", folder.name]))
        self.addCleanup(self.session.close)

    def viewer(self):
        viewer = LiveViewer(self.session, MagicMock(), app.gaze_on_scene)
        self.addCleanup(viewer.close)
        return viewer

    def test_snapshot_copies_only_requested_histories_and_keeps_all_labels(self):
        now = local_clock()
        for name in ("EEG", "Unused", "Neon_Gaze"):
            self.session.preview_data(name, [[1, 2, 3]], [now])
        _, series, _, labels = self.session.snapshot({"EEG", "Neon_Gaze"})
        self.assertEqual(set(series), {"EEG", "Neon_Gaze"})
        self.assertEqual(set(labels), {"EEG", "Unused", "Neon_Gaze"})
        self.session.preview_data("EEG", [[4, 5, 6]], [now+.01])
        self.assertEqual(len(series["EEG"]), 1)

    def test_preview_and_render_do_not_wait_for_recording_lock(self):
        viewer = self.viewer()
        held, release, finished = threading.Event(), threading.Event(), threading.Event()

        def disk_write():
            with self.session.lock:
                held.set()
                release.wait(3)

        worker = threading.Thread(target=disk_write)
        worker.start()
        try:
            self.assertTrue(held.wait(1))

            def preview():
                now = local_clock()
                self.session.preview_frame("GoPro_1", np.zeros((48, 64, 3), np.uint8), now)
                self.session.preview_data("EEG", [[1, 2]], [now])
                self.session.set_status("GoPro_1", "Ready")
                self.session.snapshot({"EEG"})
                finished.set()

            publisher = threading.Thread(target=preview)
            publisher.start()
            self.assertTrue(finished.wait(1), "Preview waited for recording I/O")
            publisher.join(1)
            viewer.update()
            viewer.draw()
            self.assertFalse(release.is_set())
        finally:
            release.set()
            worker.join(3)

    def test_envelope_bounds_vertices_and_preserves_peaks_and_missing_intervals(self):
        times = np.arange(20000, dtype=float)
        values = np.zeros(len(times))
        values[125], values[17234] = 100, -80
        x, y = trace_envelope(times, values, 400)
        self.assertLessEqual(len(x), 400)
        self.assertTrue(np.all(np.diff(x) >= 0))
        self.assertEqual(y.max(), 100)
        self.assertEqual(y.min(), -80)
        values[5123] = np.nan
        x, y = trace_envelope(times, values, 400)
        self.assertTrue(np.isnan(y[(x >= 5100) & (x < 5200)]).all())
        x, y = trace_envelope(times[:4], values[:4], 400)
        np.testing.assert_array_equal(x, times[:4])
        np.testing.assert_array_equal(y, values[:4])

    def test_blitting_reuses_layout_and_recaches_on_shape_and_channel_changes(self):
        viewer = self.viewer()
        now = local_clock()
        self.session.preview_data("Cyton_EEG", [[1, 2], [2, 3]], [now-.1, now])
        self.session.preview_data("Accel", [[1, 2, 3]], [now])
        self.session.preview_frame("Neon_Scene", np.zeros((480, 640, 3), np.uint8), now)
        viewer.selected = "Cyton_EEG"
        with patch.object(viewer.canvas, "draw", wraps=viewer.canvas.draw) as draw:
            viewer.update()
            viewer.draw()
            self.assertEqual(draw.call_count, 1)
            for _ in range(3):
                viewer.update()
                viewer.draw()
            self.assertEqual(draw.call_count, 1)
            self.assertEqual(tuple(viewer.images[-1].get_extent()), (0, 640, 480, 0))
            self.assertEqual(viewer.gaze_ax.get_ylim(), (480, 0))
            viewer.next_stream()
            viewer.update()
            viewer.draw()
            self.assertEqual(viewer.selected, "Accel")
            self.assertEqual(viewer.channel_count, 3)
            self.assertEqual(draw.call_count, 2)
            viewer._invalidate()  # The resize event uses this same callback.
            viewer.draw()
            self.assertEqual(draw.call_count, 3)

    def test_blitted_updates_match_a_full_redraw_after_text_and_frame_changes(self):
        viewer = self.viewer()
        now = local_clock()
        self.session.preview_data("EEG", [[1, 2], [3, 1]], [now-.1, now])
        viewer.selected = "EEG"
        frame = np.zeros((48, 64, 3), np.uint8)
        title, long_title = viewer.camera_axes[0].title, None
        # Titles grow, shrink, repeat and change, exercising cached text and old extents.
        for age, status in ((0, ""), (3, "ERROR: a long camera failure message"), (0, ""), (0, ""), (1, "")):
            frame = frame.copy()
            frame[:, :, 1] += 40
            self.session.preview_frame("GoPro_1", frame, now-age)
            self.session.set_status("GoPro_1", status)
            with patch("live_view.local_clock", return_value=now):
                viewer.update()
            if status:
                viewer.draw()
                long_title = title.get_window_extent()
                continue
            with patch.object(viewer.canvas, "blit") as blit:
                viewer.draw()
            if long_title is not None:
                # A GUI must also repaint where the longer message used to be.
                self.assertTrue(any(call.args[0].contains(long_title.x0, long_title.y0)
                                    and call.args[0].contains(long_title.x1, long_title.y1)
                                    for call in blit.call_args_list))
                long_title = None
        self.assertIsNotNone(viewer.background)
        blitted = np.array(viewer.canvas.buffer_rgba())
        viewer._invalidate()
        viewer.draw()
        np.testing.assert_array_equal(blitted, np.asarray(viewer.canvas.buffer_rgba()))

    def test_blits_only_animated_regions(self):
        viewer = self.viewer()
        self.session.preview_frame("GoPro_1", np.zeros((48, 64, 3), np.uint8), local_clock())
        viewer.update()
        viewer.draw()
        with patch.object(viewer.canvas, "blit") as blit:
            viewer.update()
            viewer.draw()
        area = sum(call.args[0].width*call.args[0].height for call in blit.call_args_list)
        self.assertLess(area, .6*viewer.figure.bbox.width*viewer.figure.bbox.height)
        image = viewer.images[0].get_window_extent()
        self.assertTrue(any(call.args[0].contains(image.x0+1, image.y0+1)
                            and call.args[0].contains(image.x1-1, image.y1-1) for call in blit.call_args_list))

    def test_camera_frames_are_placed_like_matplotlib_images(self):
        viewer = self.viewer()
        frame = np.zeros((90, 160, 3), np.uint8)
        frame[:30, :80] = (0, 0, 255)     # Red (BGR) top-left.
        frame[60:, 100:] = (255, 0, 0)    # Blue bottom-right.
        self.session.preview_frame("GoPro_1", frame, local_clock())
        viewer.update()
        viewer.draw()
        box = viewer.camera_axes[0].bbox
        height = viewer.canvas.buffer_rgba().shape[0]
        rows = slice(round(height-box.y1), round(height-box.y0))
        columns = slice(round(box.x0), round(box.x1))
        fast = np.array(viewer.canvas.buffer_rgba())[rows, columns, :3].astype(int)
        with patch.object(CameraImage, "_target", return_value=None):
            viewer._invalidate()
            viewer.draw()
        generic = np.asarray(viewer.canvas.buffer_rgba())[rows, columns, :3].astype(int)
        # Only interpolation at block edges may differ.
        self.assertGreater(np.mean(np.abs(fast-generic).max(axis=2) < 16), .97)
        # Vector exports use Matplotlib's generic image path.
        viewer.figure.savefig(io.BytesIO(), format="pdf")

    def test_nonblitting_canvas_falls_back_to_full_draw(self):
        with patch.object(FigureCanvasAgg, "supports_blit", False):
            viewer = self.viewer()
        self.assertFalse(viewer.blit)
        with patch.object(viewer.canvas, "draw", wraps=viewer.canvas.draw) as draw:
            viewer.update()
            viewer.draw()
            viewer.update()
            viewer.draw()
            self.assertEqual(draw.call_count, 2)

    def test_invalid_samples_do_not_crash_or_leave_stale_traces(self):
        viewer = self.viewer()
        now = local_clock()
        self.session.preview_data("EEG", [[np.nan, np.inf], [np.nan, -np.inf]], [now-.1, now])
        self.session.preview_data("Neon_Gaze", [[20, 30, 0], [np.nan, 4, 1], [9000, 3, 1]], [now]*3)
        viewer.selected = "EEG"
        with np.errstate(all="raise"):
            viewer.update()
            viewer.draw()
        self.assertFalse(len(viewer.gaze_line.get_xdata()))
        self.assertTrue(all(np.isnan(line.get_ydata()).all() for line in viewer.eeg_lines))
        with patch("live_view.local_clock", return_value=now+20):
            viewer.update()
        self.assertTrue(all(not len(line.get_ydata()) for line in viewer.eeg_lines))

    def test_camera_failure_remains_visible_with_last_frame_and_saved_heading(self):
        viewer = self.viewer()
        self.session.preview_frame("GoPro_1", np.zeros((48, 64, 3), np.uint8), local_clock()-8)
        self.session.set_status("GoPro_1", "ERROR: camera disconnected")
        viewer.update()
        viewer.draw()
        self.assertIn("camera disconnected", viewer.camera_axes[0].get_title())
        self.assertIn("age 8.", viewer.camera_axes[0].get_title())
        # Saving must include figure status as well as dynamic camera/trace artists.
        with patch.object(viewer.heading, "draw", wraps=viewer.heading.draw) as draw:
            viewer.figure.savefig(io.BytesIO(), format="png", dpi=150)
            draw.assert_called_once()
        self.assertIsNone(viewer.background)
        viewer.draw()
        self.assertEqual(viewer.canvas.buffer_rgba().shape[:2],
                         (int(viewer.figure.bbox.height), int(viewer.figure.bbox.width)))

    def test_gopro_recording_resizes_preview_only_once_per_input_frame(self):
        self.session.gopro_targets = {"GoPro_1"}
        self.session.start_gopros()
        recorder = app.GoProRecorder(self.session, "GoPro_1")
        try:
            with patch.object(self.session, "preview_frame", wraps=self.session.preview_frame) as preview:
                recorder.write(np.zeros((48, 64, 3), np.uint8), local_clock())
                preview.assert_called_once()
        finally:
            recorder.close()

    def test_sync_flash_cancel_during_gui_dispatch_does_not_emit_phantom_phase(self):
        for during_start in (True, False):
            with self.subTest(during_start=during_start):
                plotting = MagicMock()
                flash = app.SyncFlash(self.session, pyplot=plotting)
                self.session.manifest["sync_flashes"] = []
                if not during_start:
                    flash.start()
                plotting.figure.return_value.canvas.flush_events.side_effect = flash.close
                if during_start:
                    flash.start()
                else:
                    flash.due = 0
                    flash.tick()
                phases = [item["phase"] for item in self.session.manifest["sync_flashes"]]
                self.assertEqual(phases, ["CANCELLED"] if during_start else ["BEGIN", "CANCELLED"])
                self.assertIsNone(flash.figure)

    def test_sync_flash_marker_failure_still_closes_its_window(self):
        plotting = MagicMock()
        flash = app.SyncFlash(self.session, pyplot=plotting)
        flash.start()
        figure = flash.figure
        with patch.object(self.session, "sync_flash_marker", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                flash.close()
        plotting.close.assert_called_once_with(figure)
        self.assertIsNone(flash.figure)


if __name__ == "__main__":
    unittest.main()
