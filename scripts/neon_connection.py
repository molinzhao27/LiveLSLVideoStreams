"""Local-only Neon connection settings, shared by recording and diagnostics."""
from __future__ import annotations

import ipaddress
import json
from pathlib import Path

from session_layout import PACKAGE_ROOT

DEFAULT_CONFIG = PACKAGE_ROOT / "neon_connection.json"
NETWORK_HELP = (
    "Open Neon Companion and check that the phone and laptop have addresses on "
    "the same local network. A switch alone usually does not assign IP addresses: "
    "without the external network, use static addresses or a local DHCP router. "
    "See docs/OFFLINE_NETWORK.md and run Check Neon Connection.bat."
)


def connection_settings(config=DEFAULT_CONFIG, address=None, port=None):
    """CLI values override the saved settings; 'auto' overrides a saved IP."""
    path = Path(config)
    settings = {}
    if path.exists():
        try:
            settings = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Cannot read {path}: {exc}") from exc
        if not isinstance(settings, dict) or set(settings) - {"neon_address", "neon_port"}:
            raise ValueError(f"{path}: expected an object with neon_address and neon_port")
    elif path.resolve() != DEFAULT_CONFIG.resolve():
        raise ValueError(f"Connection settings file does not exist: {path}")
    address = address if address is not None else settings.get("neon_address")
    port = port if port is not None else settings.get("neon_port", 8080)
    if address is not None:
        if not isinstance(address, str):
            raise ValueError("neon_address must be an IPv4 address, null, or 'auto'")
        address = address.strip()
        if address.lower() in ("", "auto"):
            address = None
        else:
            try:
                parsed = ipaddress.IPv4Address(address)
            except ValueError as exc:
                raise ValueError("neon_address must be the phone's numeric IPv4 address or 'auto'") from exc
            if parsed.is_unspecified or parsed.is_multicast or address == "255.255.255.255":
                raise ValueError("neon_address must identify one phone")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("neon_port must be an integer in 1..65535")
    return address, port


def connect_neon(address, port, discovery_timeout):
    from pupil_labs.realtime_api.simple import Device, discover_one_device

    try:
        device = (Device(address, port) if address else
                  discover_one_device(max_search_duration_seconds=discovery_timeout))
    except Exception as exc:
        raise RuntimeError(f"Neon connection failed: {exc}. {NETWORK_HELP}") from exc
    if device is None:
        raise RuntimeError(f"No Neon discovered. Set neon_address in neon_connection.json "
                           f"to bypass discovery. {NETWORK_HELP}")
    return device
