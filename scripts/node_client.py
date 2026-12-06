"""Laptop-side client for Raspberry Pi GoPro nodes (see gopro_node.py)."""
from __future__ import annotations

import json
import os
import socket
import struct
from pathlib import Path

import requests

from session_layout import PACKAGE_ROOT

DEFAULT_NODES_CONFIG = PACKAGE_ROOT / "gopro_nodes.json"


class NodeConflict(RuntimeError):
    pass


def load_nodes(path=DEFAULT_NODES_CONFIG):
    """Read the node list; every node needs a unique name and an address."""
    config = json.loads(Path(path).read_text(encoding="utf-8"))
    port = int(config.get("http_port", 8000))
    nodes = []
    for entry in config.get("nodes", []):
        if not entry.get("address") or not entry.get("name"):
            raise ValueError(f"{path}: every node needs a name and an address")
        item = {"name": str(entry["name"]), "address": str(entry["address"]),
                "port": int(entry.get("port", port))}
        if entry.get("led_roi") is not None:
            roi = [int(v) for v in entry["led_roi"]]
            if len(roi) != 4 or roi[0] < 0 or roi[1] < 0 or roi[2] < 4 or roi[3] < 4:
                raise ValueError(f"{path}: {item['name']} led_roi must be [x, y, w, h] with w, h >= 4")
            item["led_roi"] = roi
        if entry.get("neon_reference"):
            item["neon_reference"] = True
        nodes.append(item)
    if not nodes:
        raise ValueError(f"{path}: no nodes listed")
    if len({n["name"] for n in nodes}) != len(nodes):
        raise ValueError(f"{path}: node names must be unique")
    return nodes, int(config.get("preview_base_port", 8554))


class NodeClient:
    """One client per thread: requests sessions are not shared between threads."""

    def __init__(self, address, port=8000, timeout=5.):
        self.address = address
        self.port = int(port)
        self.base = f"http://{address}:{port}"
        self.timeout = timeout
        self.http = requests.Session()

    def _call(self, method, path, **params):
        response = self.http.request(method, self.base + path, params=params or None, timeout=self.timeout)
        if response.status_code == 409:
            raise NodeConflict(response.json().get("error", "node busy"))
        if response.status_code != 200:
            try:
                detail = response.json().get("error", "")
            except ValueError:
                detail = response.text[:200]
            raise RuntimeError(f"{path}: HTTP {response.status_code} {detail}")
        return response.json()

    def start(self, session, slot, preview_port, preview_host=None):
        params = {"session": session, "slot": slot, "preview_port": preview_port}
        if preview_host:
            params["preview_host"] = preview_host
        return self._call("POST", "/start", **params)

    def stop(self):
        return self._call("POST", "/stop").get("stopped")

    def blink(self, reason="manual"):
        return self._call("POST", "/blink", reason=reason).get("blink")

    def status(self):
        return self._call("GET", "/status")

    def clock(self):
        return float(self._call("GET", "/clock")["clock"])

    def recordings(self):
        return self._call("GET", "/recordings")

    def download(self, recording_id, filename, destination, expected_size, chunk=1 << 20, progress=None):
        """Resume a partial download; returns the final size."""
        destination = Path(destination)
        have = destination.stat().st_size if destination.exists() else 0
        if have > expected_size:
            raise ValueError(f"{destination.name}: local copy is larger than the node's file")
        if have == expected_size:
            return have
        headers = {"Range": f"bytes={have}-"} if have else {}
        with self.http.get(f"{self.base}/recordings/{recording_id}/{filename}", headers=headers,
                           stream=True, timeout=max(self.timeout, 30)) as response:
            if response.status_code not in (200, 206) or (have and response.status_code != 206):
                raise RuntimeError(f"{filename}: download failed with HTTP {response.status_code}")
            with destination.open("ab") as file:
                for block in response.iter_content(chunk):
                    file.write(block)
                    have += len(block)
                    if progress:
                        progress(have)
        if have != expected_size:
            raise RuntimeError(f"{filename}: incomplete download ({have} of {expected_size} bytes)")
        return have


def _measure_offset_udp(address, port, local_clock, count=8, timeout=0.15):
    """Low-jitter UDP clock echo probe; returns None if UDP echo is unavailable."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    best = None
    try:
        for _ in range(count):
            nonce = os.urandom(8)
            before = local_clock()
            sock.sendto(nonce, (address, int(port)))
            try:
                reply, _ = sock.recvfrom(64)
            except OSError:
                if best is None:
                    return None
                continue
            after = local_clock()
            if len(reply) == 16 and reply[:8] == nonce:
                node_time = struct.unpack_from("<d", reply, 8)[0]
                trip = after - before
                if best is None or trip < best[1]:
                    best = ((before + after) / 2 - node_time, trip, (before + after) / 2)
    finally:
        sock.close()
    return best


def measure_offset(client, local_clock, count=8):
    """Laptop-minus-node clock offset from the fastest of several round trips.

    Prefers the node's lightweight UDP clock echo for sub-ms RTT jitter, falling
    back transparently to HTTP GET /clock if UDP echo is unreachable.
    """
    address = getattr(client, "address", None)
    port = getattr(client, "port", None)
    if isinstance(address, str) and isinstance(port, int) and port > 0:
        udp = _measure_offset_udp(address, port, local_clock, count=count)
        if udp is not None:
            return udp
    best = None
    for _ in range(count):
        before = local_clock()
        node_time = client.clock()
        after = local_clock()
        trip = after - before
        if best is None or trip < best[1]:
            best = ((before + after) / 2 - node_time, trip, (before + after) / 2)
    return best
