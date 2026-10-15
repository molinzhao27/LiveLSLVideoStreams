"""Small real MPEG-TS clips for node, ingest, and parser tests."""
import socket

import numpy as np


def make_ts(path, frames=60, fps=30, size=(160, 120), bframes=False, gop=15):
    """Encode a moving test pattern; H.264 when available, otherwise MPEG-4 Part 2."""
    import av
    codec = "libx264" if "libx264" in av.codecs_available else "mpeg4"
    options = {"g": str(gop), "bf": "2" if bframes else "0"}
    if codec == "libx264":
        options.update({"preset": "ultrafast", "tune": "zerolatency"} if not bframes else {"preset": "ultrafast"})
    width, height = size
    with av.open(str(path), "w", format="mpegts") as container:
        stream = container.add_stream(codec, rate=fps, options=options)
        stream.width, stream.height, stream.pix_fmt = width, height, "yuv420p"
        for i in range(frames):
            image = np.full((height, width, 3), (40 + 3 * i) % 256, dtype=np.uint8)
            x = (5 * i) % (width - 20)
            image[40:60, x:x + 20] = 255
            frame = av.VideoFrame.from_ndarray(image, format="rgb24")
            frame.pts = i
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    return path


def demuxed_pts(path):
    import av
    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        return [int(p.pts) for p in container.demux(stream) if p.pts is not None]


def free_port(kind=socket.SOCK_DGRAM):
    with socket.socket(socket.AF_INET, kind) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]
