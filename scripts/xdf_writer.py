"""Minimal XDF file writer.

pyxdf only reads XDF, so this implements the writing side of the format spec
(https://github.com/sccn/xdf/wiki/Specifications) closely enough that files are
loadable by pyxdf, LabRecorder's own tooling, and MNE.

Layout: the magic bytes "XDF:" followed by chunks. Each chunk is a
variable-length length field, a uint16 tag, and the tag's content. The length
counts the tag but not the length field itself.

Timestamps are written exactly as received so recordings stay faithful; clock
offsets go into their own chunks the way LabRecorder does it.
"""

from __future__ import annotations

import struct
from pathlib import Path

import numpy as np

XDF_MAGIC = b"XDF:"

TAG_FILE_HEADER = 1
TAG_STREAM_HEADER = 2
TAG_SAMPLES = 3
TAG_CLOCK_OFFSET = 4
TAG_BOUNDARY = 5
TAG_STREAM_FOOTER = 6

# Fixed sentinel that lets readers resynchronize after a corrupt region.
BOUNDARY_UUID = bytes(
    [0x43, 0xA5, 0x46, 0xDC, 0xCB, 0xF5, 0x41, 0x0F,
     0xB3, 0x0E, 0xD5, 0x46, 0x73, 0x83, 0xCB, 0xE4]
)

# LSL channel_format enum -> XDF format name.
LSL_FORMAT_NAMES = {
    1: "float32",
    2: "double64",
    3: "string",
    4: "int32",
    5: "int16",
    6: "int8",
    7: "int64",
}

NUMPY_DTYPES = {
    "float32": "<f4",
    "double64": "<f8",
    "int32": "<i4",
    "int16": "<i2",
    "int8": "<i1",
    "int64": "<i8",
}


def _varlen(n: int) -> bytes:
    """Variable-length integer: a byte giving the width, then the value."""
    if n < 0x100:
        return b"\x01" + struct.pack("<B", n)
    if n < 0x100000000:
        return b"\x04" + struct.pack("<I", n)
    return b"\x08" + struct.pack("<Q", n)


def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


class _StreamState:
    def __init__(self, stream_id: int, fmt: str, n_channels: int):
        self.stream_id = stream_id
        self.fmt = fmt
        self.n_channels = n_channels
        self.sample_count = 0
        self.first_timestamp: float | None = None
        self.last_timestamp: float | None = None
        # Structured dtype packs [flag][timestamp][values] exactly as XDF expects.
        if fmt != "string":
            base = NUMPY_DTYPES[fmt]
            self.record_dtype = np.dtype(
                [("flag", "u1"), ("ts", "<f8"), ("vals", base, (n_channels,))]
            )
        else:
            self.record_dtype = None


class XdfWriter:
    """Writes streams and samples into a single .xdf file."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._f = self.path.open("xb")
        self._streams: dict[int, _StreamState] = {}
        self._next_id = 1
        self._closed = False

        try:
            self._f.write(XDF_MAGIC)
            self._write_chunk(
                TAG_FILE_HEADER,
                b'<?xml version="1.0"?><info><version>1.0</version></info>',
            )
            self._write_boundary()
        except BaseException:
            self._closed = True
            self._f.close()
            raise

    def __enter__(self) -> "XdfWriter":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _write_chunk(self, tag: int, content: bytes) -> None:
        payload = struct.pack("<H", tag) + content
        self._f.write(_varlen(len(payload)))
        self._f.write(payload)

    def _write_boundary(self) -> None:
        self._write_chunk(TAG_BOUNDARY, BOUNDARY_UUID)

    def add_stream(self, info_xml: str, channel_format: int | str, n_channels: int) -> int:
        """Register a stream and write its header. Returns the new stream id.

        `info_xml` should be the sender's own metadata, e.g. pylsl's
        StreamInfo.as_xml(), so nothing from the original description is lost.
        """
        fmt = (
            LSL_FORMAT_NAMES[channel_format]
            if isinstance(channel_format, int)
            else channel_format
        )
        if fmt not in NUMPY_DTYPES and fmt != "string":
            raise ValueError(f"unsupported channel format: {fmt}")

        stream_id = self._next_id
        self._next_id += 1
        self._streams[stream_id] = _StreamState(stream_id, fmt, n_channels)

        xml = info_xml if info_xml.lstrip().startswith("<?xml") else '<?xml version="1.0"?>' + info_xml
        self._write_chunk(
            TAG_STREAM_HEADER, struct.pack("<I", stream_id) + xml.encode("utf-8")
        )
        return stream_id

    def write_samples(self, stream_id: int, timestamps, samples) -> None:
        """Append a chunk of samples. `samples` is a sequence of per-sample sequences."""
        state = self._streams[stream_id]
        n = len(samples)
        timestamps = np.asarray(timestamps, dtype="<f8")
        if timestamps.shape != (n,):
            raise ValueError("Expected exactly one timestamp per sample")
        if n == 0:
            return

        body = struct.pack("<I", stream_id) + _varlen(n)

        if state.fmt == "string":
            parts = [body]
            for stamp, sample in zip(timestamps, samples):
                parts.append(b"\x08" + struct.pack("<d", float(stamp)))
                values = sample if isinstance(sample, (list, tuple)) else [sample]
                if len(values) != state.n_channels:
                    raise ValueError(f"Expected {state.n_channels} channels per sample")
                for value in values:
                    raw = str(value).encode("utf-8")
                    parts.append(_varlen(len(raw)) + raw)
            content = b"".join(parts)
        else:
            values = np.asarray(samples)
            if values.shape != (n, state.n_channels):
                raise ValueError(f"Expected {state.n_channels} channels per sample")
            records = np.empty(n, dtype=state.record_dtype)
            # 8 means "an 8-byte timestamp follows"; 0 would mean "deduce it".
            records["flag"] = 8
            records["ts"] = timestamps
            records["vals"] = values
            content = body + records.tobytes()

        self._write_chunk(TAG_SAMPLES, content)

        state.sample_count += n
        if state.first_timestamp is None:
            state.first_timestamp = float(timestamps[0])
        state.last_timestamp = float(timestamps[-1])

    def write_clock_offset(self, stream_id: int, collection_time: float, offset: float) -> None:
        self._write_chunk(
            TAG_CLOCK_OFFSET,
            struct.pack("<Idd", stream_id, float(collection_time), float(offset)),
        )

    def _write_footer(self, state: _StreamState) -> None:
        first = state.first_timestamp if state.first_timestamp is not None else 0.0
        last = state.last_timestamp if state.last_timestamp is not None else 0.0
        span = last - first
        measured = state.sample_count / span if state.sample_count > 1 and span > 0 else 0.0
        xml = (
            '<?xml version="1.0"?><info>'
            f"<first_timestamp>{first!r}</first_timestamp>"
            f"<last_timestamp>{last!r}</last_timestamp>"
            f"<sample_count>{state.sample_count}</sample_count>"
            f"<measured_srate>{measured!r}</measured_srate>"
            "</info>"
        )
        self._write_chunk(
            TAG_STREAM_FOOTER,
            struct.pack("<I", state.stream_id) + xml.encode("utf-8"),
        )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._write_boundary()
            for state in self._streams.values():
                self._write_footer(state)
        finally:
            self._f.close()

    @property
    def sample_counts(self) -> dict[int, int]:
        return {sid: s.sample_count for sid, s in self._streams.items()}


def _self_test() -> int:
    """Write a small file and read it back with pyxdf to prove the format is valid."""
    import tempfile

    import pyxdf

    numeric_xml = (
        '<?xml version="1.0"?><info><name>TestNumeric</name><type>EEG</type>'
        "<channel_count>3</channel_count><nominal_srate>100</nominal_srate>"
        "<channel_format>float32</channel_format><source_id>selftest</source_id>"
        "<desc><channels>"
        "<channel><label>C1</label><unit>uV</unit></channel>"
        "<channel><label>C2</label><unit>uV</unit></channel>"
        "<channel><label>C3</label><unit>uV</unit></channel>"
        "</channels></desc></info>"
    )
    marker_xml = (
        '<?xml version="1.0"?><info><name>TestMarkers</name><type>Markers</type>'
        "<channel_count>1</channel_count><nominal_srate>0</nominal_srate>"
        "<channel_format>string</channel_format><source_id>selftest</source_id></info>"
    )

    n = 500
    t0 = 1000.0
    stamps = t0 + np.arange(n) / 100.0
    data = np.column_stack(
        [np.sin(2 * np.pi * 10 * (stamps - t0)), np.arange(n), np.ones(n)]
    ).astype(np.float32)

    # Each self-test owns its output; XdfWriter refuses to replace recordings.
    with tempfile.NamedTemporaryFile(prefix="xdf_writer_selftest_", suffix=".xdf", delete=False) as file:
        path = Path(file.name)
    path.unlink()
    with XdfWriter(path) as w:
        sid = w.add_stream(numeric_xml, 1, 3)
        mid = w.add_stream(marker_xml, 3, 1)
        w.write_clock_offset(sid, t0, 0.001)
        for start in range(0, n, 50):
            block = slice(start, start + 50)
            w.write_samples(sid, stamps[block], data[block])
        w.write_samples(mid, [t0 + 1.0, t0 + 2.5], [["start"], ["stop"]])

    streams, header = pyxdf.load_xdf(str(path))
    by_name = {s["info"]["name"][0]: s for s in streams}
    ok = True

    def check(label: str, condition: bool) -> None:
        nonlocal ok
        ok = ok and condition
        print(f"  [{'pass' if condition else 'FAIL'}] {label}")

    print(f"Self-test file: {path}")
    check("file header version present", header["info"]["version"][0] == "1.0")
    check("both streams read back", len(streams) == 2)

    num = by_name.get("TestNumeric")
    check("numeric stream present", num is not None)
    if num is not None:
        check("sample count matches", num["time_series"].shape == (n, 3))
        check("values survive round-trip", np.allclose(num["time_series"], data, atol=1e-5))
        check("timestamps survive round-trip", np.allclose(num["time_stamps"], stamps, atol=1e-9))
        labels = [c["label"][0] for c in num["info"]["desc"][0]["channels"][0]["channel"]]
        check("channel labels preserved", labels == ["C1", "C2", "C3"])

    mrk = by_name.get("TestMarkers")
    check("marker stream present", mrk is not None)
    if mrk is not None:
        check("marker text preserved", [v[0] for v in mrk["time_series"]] == ["start", "stop"])

    print("\nSELF-TEST PASSED" if ok else "\nSELF-TEST FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(_self_test())
