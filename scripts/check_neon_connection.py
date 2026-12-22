"""Check local Neon discovery, scene video and gaze without starting a recording."""
import argparse
import math
import socket
import time

from neon_connection import (
    DEFAULT_CONFIG,
    NETWORK_HELP,
    connect_neon,
    connection_settings,
)


def check_connection(address, port, duration=10, discovery_timeout=10):
    if address:
        print(f"Checking local connection to {address}:{port} ...", flush=True)
        with socket.create_connection((address, port), timeout=5) as connection:
            print(f"Laptop interface address: {connection.getsockname()[0]}", flush=True)
    else:
        print("Discovering Neon on the local network ...", flush=True)
    device = connect_neon(address, port, discovery_timeout)
    try:
        print(f"Connected to {device.phone_name} ({device.phone_ip}).", flush=True)
        print("Checking scene and gaze; no recording is started or saved.", flush=True)
        end = time.monotonic() + duration
        frames = gaze = 0
        while time.monotonic() < end:
            if device.receive_scene_video_frame(timeout_seconds=.2) is not None:
                frames += 1
            if device.receive_gaze_datum(timeout_seconds=.2) is not None:
                gaze += 1
        print(f"Received {frames} scene frames and {gaze} gaze samples.", flush=True)
        if not frames or not gaze:
            print("INCOMPLETE: check glasses, Companion streaming settings and firewall access.")
            return 1
        print("PASS: local scene and gaze are reachable. Use SYNC FLASH when recording.")
        print("For an offline test, run this with the external uplink disconnected.")
        return 0
    finally:
        device.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--network-config", default=DEFAULT_CONFIG)
    parser.add_argument("--neon-address", help="phone IPv4 address, or auto")
    parser.add_argument("--neon-port", type=int)
    parser.add_argument("--duration", type=float, default=10)
    args = parser.parse_args(argv)
    if not math.isfinite(args.duration) or args.duration <= 0:
        parser.error("--duration must be finite and positive")
    try:
        address, port = connection_settings(args.network_config, args.neon_address, args.neon_port)
        return check_connection(address, port, args.duration)
    except (Exception, KeyboardInterrupt) as exc:
        print(f"Connection check failed: {exc}\n{NETWORK_HELP}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
