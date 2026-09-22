import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pyxdf

from xdf_writer import XdfWriter


class XdfWriterTests(unittest.TestCase):
    def test_header_failure_closes_the_new_file(self):
        from unittest.mock import MagicMock
        file = MagicMock()
        file.write.side_effect = OSError("disk full")
        with tempfile.TemporaryDirectory() as folder, patch.object(Path, "open", return_value=file):
            with self.assertRaisesRegex(OSError, "disk full"):
                XdfWriter(Path(folder) / "streams.xdf")
        file.close.assert_called_once()

    def test_existing_recording_is_never_truncated(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "streams.xdf"
            path.write_bytes(b"previous recording")
            with self.assertRaises(FileExistsError):
                XdfWriter(path)
            self.assertEqual(path.read_bytes(), b"previous recording")

    def test_invalid_dimensions_are_rejected_without_changing_recording(self):
        for fmt in ("string", "double64"):
            with self.subTest(fmt=fmt), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "streams.xdf"
                xml = (f"<info><name>Test</name><type>Test</type><channel_count>2</channel_count>"
                       f"<nominal_srate>0</nominal_srate><channel_format>{fmt}</channel_format></info>")
                valid = [["a", "b"], ["c", "d"]] if fmt == "string" else [[1, 2], [3, 4]]
                with XdfWriter(path) as writer:
                    sid = writer.add_stream(xml, fmt, 2)
                    for stamps, samples in [([10], valid), ([10, 11, 12], valid),
                                            ([[10], [11]], valid), ([10], []),
                                            ([10, 11], [[1], [2, 3, 4]]),
                                            ([10, 11], [[1, 2, 3], [4]])]:
                        with self.subTest(stamps=stamps, samples=samples):
                            position = writer._f.tell()
                            with self.assertRaises(ValueError):
                                writer.write_samples(sid, stamps, samples)
                            self.assertEqual(writer._f.tell(), position)
                            self.assertEqual(writer.sample_counts[sid], 0)
                    writer.write_samples(sid, [10, 11], valid)
                streams, _ = pyxdf.load_xdf(str(path), synchronize_clocks=False, dejitter_timestamps=False)
                np.testing.assert_array_equal(streams[0]["time_stamps"], [10, 11])
                np.testing.assert_array_equal(streams[0]["time_series"], valid)

    def test_footer_failure_still_closes_file(self):
        with tempfile.TemporaryDirectory() as folder:
            writer = XdfWriter(Path(folder) / "streams.xdf")
            writer.add_stream("<info/>", "double64", 1)
            with patch.object(writer, "_write_footer", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    writer.close()
            self.assertTrue(writer._f.closed)
            writer.close()
