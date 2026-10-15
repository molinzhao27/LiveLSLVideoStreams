"""Find video frames and their camera timestamps in an MPEG-TS byte stream.

GoPro webcam mode sends H.264 inside MPEG-TS over UDP. Each video PES packet
starts one access unit (frame) and carries the camera's 90 kHz presentation
timestamp (PTS). This parser reads only packet headers, so a Raspberry Pi can
index a live stream without decoding it. Bytes are never modified: the saved
stream stays exactly what the camera sent.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

PACKET = 188
SYNC = 0x47
PTS_HZ = 90000
PTS_WRAP = 1 << 33
# PMT stream types for video: MPEG-1/2, MPEG-4 Part 2, H.264, HEVC.
VIDEO_STREAM_TYPES = {0x01, 0x02, 0x10, 0x1B, 0x24}


@dataclass(frozen=True)
class TsFrame:
    index: int          # consecutive from zero in stream order
    pts: int            # unwrapped 90 kHz camera ticks (may jump if the camera restarts)
    arrival: float      # receive time of the datagram that started the frame (caller's clock)
    offset: int         # byte offset of the TS packet that started the frame
    keyframe: bool      # random-access indicator set by the muxer (informational)


class PtsUnwrapper:
    """Extend 33-bit PTS values; tolerate small backward steps from B-frames."""

    def __init__(self):
        self.last = None
        self.wraps = 0

    def __call__(self, raw: int) -> int:
        if self.last is not None:
            delta = raw - self.last
            if delta < -PTS_WRAP // 2:
                self.wraps += 1
            elif delta > PTS_WRAP // 2:
                # A reordered frame from before the wrap: do not count it twice.
                return raw + (self.wraps - 1) * PTS_WRAP
        self.last = raw
        return raw + self.wraps * PTS_WRAP


def _section(payload: bytes) -> bytes | None:
    if not payload:
        return None
    start = 1 + payload[0]  # pointer_field
    section = payload[start:]
    if len(section) < 3:
        return None
    length = ((section[1] & 0x0F) << 8) | section[2]
    if len(section) < 3 + length:
        return None  # multi-packet sections never occur in camera streams; ignore
    return section[:3 + length]


def _pes_pts(header: bytes) -> int | None:
    """Return the PTS of a PES header, None if absent, or -1 if incomplete."""
    if len(header) < 9:
        return -1
    if header[0:3] != b"\x00\x00\x01":
        return None
    if not header[7] & 0x80:
        return None
    if len(header) < 14:
        return -1
    p = header[9:14]
    return (((p[0] >> 1) & 0x07) << 30) | (p[1] << 22) | ((p[2] >> 1) << 15) | (p[3] << 7) | (p[4] >> 1)


class TsIndexer:
    """Incremental parser: feed bytes as they arrive, get the frames they start."""

    def __init__(self):
        self._carry = b""
        self.position = 0          # stream byte offset of the next byte fed
        self.video_pid = None
        self.stream_type = None
        self._pmt_pids = set()
        self._unwrap = PtsUnwrapper()
        self._pending = None       # (header bytes, offset, arrival, keyframe) awaiting a full PES header
        self._cc = {}
        self.frames = 0
        self.packets = 0
        self.continuity_errors = 0
        self.transport_errors = 0
        self.resyncs = 0
        self.missing_pts = 0

    def stats(self) -> dict:
        return {"packets": self.packets, "frames": self.frames, "video_pid": self.video_pid,
                "stream_type": self.stream_type, "continuity_errors": self.continuity_errors,
                "transport_errors": self.transport_errors, "resyncs": self.resyncs,
                "frames_without_pts": self.missing_pts}

    def feed(self, data: bytes, arrival: float = float("nan")) -> list[TsFrame]:
        buffer = self._carry + bytes(data)
        base = self.position - len(self._carry)
        self.position += len(data)
        frames = []
        i = 0
        end = len(buffer)
        while end - i >= PACKET:
            if buffer[i] != SYNC:
                found = self._resync(buffer, i)
                self.resyncs += 1
                if found is None:
                    i = max(i, end - PACKET + 1)
                    break
                i = found
                continue
            self._packet(buffer, i, base + i, arrival, frames)
            i += PACKET
        self._carry = buffer[i:]
        return frames

    @staticmethod
    def _resync(buffer: bytes, start: int) -> int | None:
        index = buffer.find(bytes([SYNC]), start + 1)
        while index != -1:
            if index + PACKET >= len(buffer) or buffer[index + PACKET] == SYNC:
                return index
            index = buffer.find(bytes([SYNC]), index + 1)
        return None

    def _packet(self, buffer, i, offset, arrival, frames):
        self.packets += 1
        b1, b2, b3 = buffer[i + 1], buffer[i + 2], buffer[i + 3]
        if b1 & 0x80:
            self.transport_errors += 1
        pusi = bool(b1 & 0x40)
        pid = ((b1 & 0x1F) << 8) | b2
        control = (b3 >> 4) & 0x03
        payload_start = i + 4
        keyframe = discontinuity = False
        if control & 0x02:
            length = buffer[i + 4]
            if length:
                flags = buffer[i + 5]
                discontinuity = bool(flags & 0x80)
                keyframe = bool(flags & 0x40)
            payload_start += 1 + length
        has_payload = bool(control & 0x01) and payload_start < i + PACKET
        if pid == 0x1FFF:
            return
        if has_payload:
            counter = b3 & 0x0F
            previous = self._cc.get(pid)
            if (previous is not None and not discontinuity and counter != (previous + 1) & 0x0F
                    and counter != previous):
                self.continuity_errors += 1
            self._cc[pid] = counter
        if not has_payload:
            return
        payload = buffer[payload_start:i + PACKET]
        if pid == 0 and pusi:
            self._parse_pat(payload)
        elif pid in self._pmt_pids and pusi:
            self._parse_pmt(payload)
        elif pid == self.video_pid:
            if pusi:
                self._finish_pending(frames)
                self._pending = (payload, offset, arrival, keyframe)
                self._finish_pending(frames, only_if_ready=True)
            elif self._pending is not None:
                header, start, when, key = self._pending
                self._pending = (header + payload, start, when, key)
                self._finish_pending(frames, only_if_ready=True)

    def _finish_pending(self, frames, only_if_ready=False):
        if self._pending is None:
            return
        header, offset, arrival, keyframe = self._pending
        pts = _pes_pts(header)
        if pts == -1 and only_if_ready:
            return
        self._pending = None
        if pts is None or pts == -1:
            self.missing_pts += 1
            return
        frames.append(TsFrame(self.frames, self._unwrap(pts), arrival, offset, keyframe))
        self.frames += 1

    def _parse_pat(self, payload):
        section = _section(payload)
        if section is None or section[0] != 0x00:
            return
        body = section[8:len(section) - 4]
        for k in range(0, len(body) - 3, 4):
            program = (body[k] << 8) | body[k + 1]
            if program:
                self._pmt_pids.add(((body[k + 2] & 0x1F) << 8) | body[k + 3])

    def _parse_pmt(self, payload):
        section = _section(payload)
        if section is None or section[0] != 0x02:
            return
        info_length = ((section[10] & 0x0F) << 8) | section[11]
        k = 12 + info_length
        end = len(section) - 4
        while k + 5 <= end:
            stream_type = section[k]
            pid = ((section[k + 1] & 0x1F) << 8) | section[k + 2]
            es_length = ((section[k + 3] & 0x0F) << 8) | section[k + 4]
            if stream_type in VIDEO_STREAM_TYPES and self.video_pid is None:
                self.video_pid, self.stream_type = pid, stream_type
            k += 5 + es_length


def index_files(paths, chunk=1 << 20) -> tuple[list[TsFrame], dict]:
    """Index saved segments as one continuous byte stream (no arrival times)."""
    indexer = TsIndexer()
    frames = []
    for path in paths:
        with Path(path).open("rb") as file:
            while block := file.read(chunk):
                frames.extend(indexer.feed(block))
    return frames, indexer.stats()
