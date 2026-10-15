import csv
import json
import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

from neon_sync import sync_neon
from xdf_writer import XdfWriter

PHONE0 = 1_790_000_000.
DRIFT = 30e-6
SEND_DELAY, GAZE_DELAY = .015, .005


def lsl_of(phone):
    return np.asarray(phone, dtype=float) - PHONE0 + 500. + DRIFT * (np.asarray(phone, dtype=float) - PHONE0)


def phone_of(lsl):
    return (lsl - 500.) / (1 + DRIFT) + PHONE0


def header(name, kind, labels, fmt="double64"):
    channels = "".join(f"<channel><label>{label}</label></channel>" for label in labels)
    return (f"<info><name>{name}</name><type>{kind}</type><channel_count>{len(labels)}</channel_count>"
            f"<nominal_srate>0</nominal_srate><channel_format>{fmt}</channel_format><source_id>{name}</source_id>"
            f"<desc><channels>{channels}</channels></desc></info>")


def make_session(root, offsets=True):
    raw = root / "raw"
    raw.mkdir(parents=True)
    rng = np.random.default_rng(1)
    markers = {"FLASH A": lsl_of(PHONE0 + 100), "FLASH B": lsl_of(PHONE0 + 400)}
    with XdfWriter(raw / "streams.xdf") as writer:
        if offsets:
            labels = ["lsl_minus_phone", "pc_unix_minus_phone", "pc_unix_minus_lsl", "round_trip_min",
                      "round_trip_median", "measurements"]
            sid = writer.add_stream(header("Neon_ClockOffset", "ClockOffset", labels), "double64", 6)
            phone = PHONE0 + np.arange(0, 601, 60.)
            offset = lsl_of(phone) - phone + rng.normal(0, .0002, len(phone))
            offset[5] += .04  # one bad Wi-Fi measurement
            values = np.column_stack([offset, offset + 7, np.full(len(phone), 7.), np.full(len(phone), .004),
                                      np.full(len(phone), .006), np.full(len(phone), 40.)])
            writer.write_samples(sid, lsl_of(phone) + .001, values)
        sid = writer.add_stream(header("Neon_Gaze", "Gaze", ["gaze_x", "gaze_y", "worn", "source_unix_seconds"]),
                                "double64", 4)
        phone = PHONE0 + np.arange(0, 600, 1 / 200)
        receipt = lsl_of(phone) + GAZE_DELAY + rng.exponential(.003, len(phone))
        writer.write_samples(sid, receipt, np.column_stack([np.ones((len(phone), 3)), phone]))
        sid = writer.add_stream(header("Session_Events", "Markers", ["event"], "string"), "string", 1)
        writer.write_samples(sid, list(markers.values()), [[name] for name in markers])
    (raw / "session.json").write_text(json.dumps({"finished": "test", "videos": []}))
    return markers


def write_csv(path, header_row, rows):
    with path.open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(header_row)
        writer.writerows(rows)


def scene_video(path, frames):
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 30, (64, 48))
    for i in range(frames):
        writer.write(np.full((48, 64, 3), i * 8 % 255, np.uint8))
    writer.release()


def cloud_export(folder, markers, scene_frames=30, timestamps=30):
    folder.mkdir()
    gaze_phone = PHONE0 + np.linspace(1, 590, 400)
    write_csv(folder / "gaze.csv", ["section id", "recording id", "timestamp [ns]", "gaze x [px]", "gaze y [px]", "worn"],
              [["s", "r", int(round(p * 1e9)), 1, 2, 1] for p in gaze_phone])
    write_csv(folder / "fixations.csv", ["section id", "recording id", "fixation id", "start timestamp [ns]",
                                         "end timestamp [ns]", "duration [ms]"],
              [["s", "r", 1, int((PHONE0 + 50) * 1e9), int((PHONE0 + 50.3) * 1e9), 300]])
    write_csv(folder / "events.csv", ["recording id", "timestamp [ns]", "name", "type"],
              [["r", int(PHONE0 * 1e9), "recording.begin", "recording"]] +
              [["r", int(round((phone_of(t) + SEND_DELAY) * 1e9)), name, "recording"] for name, t in markers.items()])
    write_csv(folder / "world_timestamps.csv", ["section id", "recording id", "timestamp [ns]"],
              [["s", "r", int((PHONE0 + 2 + i / 30) * 1e9)] for i in range(timestamps)])
    scene_video(folder / "7131b39b_0.0-600.0.mp4", scene_frames)
    return gaze_phone


def read_rows(path):
    with path.open(newline="") as file:
        return list(csv.DictReader(file))


class NeonSyncTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        self.session = self.root / "session"

    def tearDown(self):
        self.folder.cleanup()

    def test_cloud_export_maps_to_lsl_within_half_a_millisecond(self):
        markers = make_session(self.session)
        gaze_phone = cloud_export(self.root / "neon", markers)
        output, report = sync_neon(self.session, self.root / "neon", register_scene=True)
        rows = read_rows(output / "gaze.csv")
        self.assertEqual(list(rows[0])[:4], ["section id", "recording id", "timestamp [ns]", "timestamp [lsl s]"])
        mapped = np.array([float(r["timestamp [lsl s]"]) for r in rows])
        self.assertLess(np.abs(mapped - lsl_of(gaze_phone)).max(), .0005)
        fixation = read_rows(output / "fixations.csv")[0]
        self.assertAlmostEqual(float(fixation["end timestamp [lsl s]"]) - float(fixation["start timestamp [lsl s]"]), .3, 4)
        self.assertIn("time-echo", report["clock"]["method"])
        self.assertAlmostEqual(report["clock"]["drift_ppm"], DRIFT * 1e6, delta=5)
        events = report["checks"]["events_sent_to_phone_ms"]
        self.assertEqual(events["matched"], 2)
        self.assertAlmostEqual(events["median"], SEND_DELAY * 1000, delta=1)
        self.assertAlmostEqual(report["checks"]["live_gaze_delivery_ms"]["p1"], GAZE_DELAY * 1000, delta=1)
        manifest = json.loads((self.session / "raw" / "session.json").read_text())
        scene = next(v for v in manifest["videos"] if v["name"] == "Neon_Companion_Scene")
        self.assertEqual(scene["frames"], 30)
        self.assertFalse(scene["frame_clock_in_xdf"])
        frames = read_rows(self.session / "raw" / scene["frame_times"])
        self.assertEqual([int(r["frame_index"]) for r in frames], list(range(30)))
        self.assertEqual(manifest["neon_sync"][0]["folder"], output.name)
        # A second run never overwrites the first output.
        self.assertEqual(sync_neon(self.session, self.root / "neon")[0].name, "neon_companion_2")

    def test_without_offset_checks_falls_back_to_live_gaze_delay(self):
        markers = make_session(self.session, offsets=False)
        gaze_phone = cloud_export(self.root / "neon", markers)
        output, report = sync_neon(self.session, self.root / "neon")
        self.assertIn("fallback", report["clock"]["method"])
        mapped = np.array([float(r["timestamp [lsl s]"]) for r in read_rows(output / "gaze.csv")])
        # The fallback includes the smallest delivery delay (GAZE_DELAY here).
        error = mapped - lsl_of(gaze_phone)
        self.assertLess(np.abs(error - GAZE_DELAY).max(), .002)

    def test_native_recording_time_files_and_events(self):
        markers = make_session(self.session)
        folder = self.root / "native"
        folder.mkdir()
        names = list(markers)
        (folder / "event.txt").write_text("\n".join(["recording.begin"] + names) + "\n")
        np.array([int(PHONE0 * 1e9)] + [int(round((phone_of(markers[n]) + SEND_DELAY) * 1e9)) for n in names],
                 dtype="<i8").tofile(folder / "event.time")
        scene_phone = PHONE0 + 3 + np.arange(20) / 30
        np.array(np.round(scene_phone * 1e9), dtype="<i8").tofile(folder / "Neon Scene Camera v1 ps1.time")
        scene_video(folder / "Neon Scene Camera v1 ps1.mp4", 20)
        output, report = sync_neon(self.session, folder)
        events = read_rows(output / "events.csv")
        self.assertEqual([e["name"] for e in events], ["recording.begin"] + names)
        self.assertAlmostEqual(report["checks"]["events_sent_to_phone_ms"]["median"], SEND_DELAY * 1000, delta=1)
        frames = read_rows(output / "Neon_Companion_Scene.frames.csv")
        self.assertLess(np.abs(np.array([float(r["lsl_timestamp"]) for r in frames]) - lsl_of(scene_phone)).max(), .0005)
        self.assertTrue((output / "Neon Scene Camera v1 ps1.lsl.csv").exists())

    def test_frame_count_mismatch_leaves_nothing_behind(self):
        markers = make_session(self.session)
        cloud_export(self.root / "neon", markers, scene_frames=30, timestamps=29)
        with self.assertRaises(ValueError):
            sync_neon(self.session, self.root / "neon", register_scene=True)
        self.assertFalse((self.session / "neon_companion").exists())
        self.assertFalse((self.session / "raw" / "Neon_Companion_Scene.mp4").exists())
        manifest = json.loads((self.session / "raw" / "session.json").read_text())
        self.assertNotIn("neon_sync", manifest)


if __name__ == "__main__":
    unittest.main()
