import random
import tempfile
import unittest
from pathlib import Path

from ts_frames import PACKET, PTS_WRAP, PtsUnwrapper, TsIndexer, index_files

from tests.ts_helpers import demuxed_pts, make_ts


class TsFramesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        root = Path(cls.folder.name)
        cls.plain = make_ts(root / "plain.ts", frames=45)
        cls.reordered = make_ts(root / "bframes.ts", frames=45, bframes=True)

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_frames_and_pts_match_the_ffmpeg_demuxer(self):
        for path in (self.plain, self.reordered):
            frames, stats = index_files([path])
            self.assertEqual([f.pts for f in frames], demuxed_pts(path))
            self.assertEqual([f.index for f in frames], list(range(len(frames))))
            self.assertEqual(stats["continuity_errors"], 0)
            self.assertTrue(frames[0].keyframe)

    def test_arbitrary_datagram_sizes_give_identical_frames_and_offsets(self):
        data = self.plain.read_bytes()
        whole = TsIndexer().feed(data)
        indexer, pieces, position = TsIndexer(), [], 0
        rng = random.Random(3)
        while position < len(data):
            size = rng.choice([1, 7, 188, 500, 1316, 4096])
            pieces += indexer.feed(data[position:position + size], arrival=position)
            position += size
        self.assertEqual([(f.pts, f.offset) for f in pieces], [(f.pts, f.offset) for f in whole])
        # The arrival time is that of the datagram completing the frame's PES header.
        self.assertTrue(all(f.arrival <= f.offset + PACKET for f in pieces))

    def test_lost_packet_is_counted_and_parsing_continues(self):
        data = self.plain.read_bytes()
        middle = (len(data) // PACKET // 2) * PACKET
        indexer = TsIndexer()
        frames = indexer.feed(data[:middle] + data[middle + PACKET:])
        self.assertGreaterEqual(indexer.continuity_errors, 1)
        self.assertGreaterEqual(len(frames), len(demuxed_pts(self.plain)) - 1)

    def test_garbage_bytes_trigger_resync_without_losing_frames(self):
        data = self.plain.read_bytes()
        middle = (len(data) // PACKET // 2) * PACKET
        indexer = TsIndexer()
        frames = indexer.feed(data[:middle] + b"\x00garbage\x47\x47junk" + data[middle:])
        self.assertGreaterEqual(indexer.resyncs, 1)
        self.assertEqual([f.pts for f in frames], demuxed_pts(self.plain))

    def test_segments_index_as_one_stream(self):
        data = self.plain.read_bytes()
        cut = len(data) // 3 * 2 + 5  # not on a packet boundary
        with tempfile.TemporaryDirectory() as folder:
            first, second = Path(folder) / "a.ts", Path(folder) / "b.ts"
            first.write_bytes(data[:cut])
            second.write_bytes(data[cut:])
            frames, _ = index_files([first, second])
        self.assertEqual([f.pts for f in frames], demuxed_pts(self.plain))

    def test_pts_unwrap_continues_past_33_bits_and_tolerates_reordering(self):
        unwrap = PtsUnwrapper()
        raw = [PTS_WRAP - 6000, PTS_WRAP - 3000, 0, PTS_WRAP - 1500, 3000, 6000]
        values = [unwrap(v) for v in raw]
        self.assertEqual(values, [PTS_WRAP - 6000, PTS_WRAP - 3000, PTS_WRAP, PTS_WRAP - 1500,
                                  PTS_WRAP + 3000, PTS_WRAP + 6000])


if __name__ == "__main__":
    unittest.main()
