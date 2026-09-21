"""Wireless GoPro control over the Open GoPro HTTP API (HERO9 Black and newer).

Uses the documented HTTP endpoints rather than the open-gopro SDK, whose Python
API has shifted between releases. Only `requests` is needed.

Two transports work with the same endpoints:
  * Camera access point - connect this PC's Wi-Fi to the camera, base URL
    http://10.5.5.9:8080. Enable on the camera under
    Connections > Connect Device > GoPro Quik App.
  * COHN (HERO12/13) - the camera joins your existing network; pass the camera's
    address plus the COHN credentials.

Wireless shutter commands carry 100-500 ms of jitter, so never treat the start
command as the video's time origin. Use a sync flash for alignment and treat
these calls as convenience only.
"""

from __future__ import annotations

import re
import socket
from concurrent.futures import ThreadPoolExecutor

import requests

# Host-side address of a USB-attached camera's adapter, e.g. 172.24.106.55.
USB_IFACE_RE = re.compile(r"^172\.2\d\.1\d\d\.\d+$")

AP_BASE_URL = "http://10.5.5.9:8080"


def usb_base_url(serial: str) -> str:
    """USB base URL for a camera, derived from its serial number.

    Over USB the camera appears as a network adapter at 172.2X.1YZ.51, where XYZ
    are the last three digits of the serial (Connections > Camera Info).
    """
    digits = "".join(c for c in serial if c.isdigit())
    if len(digits) < 3:
        raise ValueError(f"need at least 3 digits of serial number, got {serial!r}")
    x, y, z = digits[-3:]
    return f"http://172.2{x}.1{y}{z}.51:8080"

# Open GoPro status IDs.
STATUS_BUSY = 8
STATUS_ENCODING = 10


class GoProError(RuntimeError):
    pass


def _host_addresses() -> list[str]:
    """IPv4 addresses of this machine's adapters."""
    addresses: set[str] = set()
    try:
        import psutil  # optional, but enumerates adapters more reliably

        for addrs in psutil.net_if_addrs().values():
            for addr in addrs:
                if addr.family == socket.AF_INET:
                    addresses.add(addr.address)
    except ImportError:
        try:
            addresses.update(socket.gethostbyname_ex(socket.gethostname())[2])
        except socket.gaierror:
            pass
    return sorted(addresses)


def discover_usb_cameras(timeout: float = 2.0) -> list["GoProHttp"]:
    """Find every USB-attached camera by probing each GoPro-shaped adapter subnet.

    Each camera creates its own 172.2X.1YZ.0/24 adapter with the camera at .51,
    so several cameras coexist without any address conflict.
    """
    candidates = []
    for host_ip in _host_addresses():
        if USB_IFACE_RE.match(host_ip):
            subnet = host_ip.rsplit(".", 1)[0]
            candidates.append((f"http://{subnet}.51:8080", host_ip))

    def probe(candidate: tuple[str, str]) -> GoProHttp | None:
        url, host_ip = candidate
        camera = GoProHttp(base_url=url, timeout=timeout, wired=True)
        try:
            camera.connect()
            camera.host_ip = host_ip
            return camera
        except GoProError:
            return None

    if not candidates:
        return []
    with ThreadPoolExecutor(max_workers=len(candidates)) as pool:
        found = list(pool.map(probe, candidates))
    return [c for c in found if c is not None]


class GoProFarm:
    """Drives several cameras at once, issuing each command in parallel."""

    def __init__(self, cameras: list["GoProHttp"] | None = None):
        self.cameras: list[GoProHttp] = cameras or []

    def __len__(self) -> int:
        return len(self.cameras)

    def _each(self, fn) -> dict[str, str]:
        if not self.cameras:
            return {}
        # Parallel so the cameras start within a few ms of each other rather
        # than serially; the sync flash still does the real alignment.
        with ThreadPoolExecutor(max_workers=len(self.cameras)) as pool:
            futures = {pool.submit(fn, cam): cam for cam in self.cameras}
            results = {}
            for future, cam in futures.items():
                try:
                    results[cam.label] = future.result() or "ok"
                except Exception as exc:
                    results[cam.label] = f"FAILED ({exc})"
        return results

    def start_all(self) -> dict[str, str]:
        return self._each(lambda c: c.start_recording())

    def stop_all(self) -> dict[str, str]:
        return self._each(lambda c: (c.stop_recording(), c.last_captured())[1])

    def keep_alive_all(self) -> None:
        self._each(lambda c: c.keep_alive())

    def labels(self) -> list[str]:
        return [c.label for c in self.cameras]


class GoProHttp:
    """Thin client for the Open GoPro HTTP control endpoints."""

    def __init__(
        self,
        base_url: str = AP_BASE_URL,
        timeout: float = 5.0,
        cohn_user: str | None = None,
        cohn_password: str | None = None,
        verify: bool | str = True,
        wired: bool = False,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.wired = wired
        self.session = requests.Session()
        if cohn_user and cohn_password:
            self.session.auth = (cohn_user, cohn_password)
        self.session.verify = verify
        self.info: dict = {}
        # Our address on this camera's USB subnet; the camera streams to it.
        self.host_ip: str | None = None

    def _get(self, path: str, params: dict | None = None) -> dict:
        url = f"{self.base_url}{path}"
        try:
            response = self.session.get(url, params=params, timeout=self.timeout)
        except requests.RequestException as exc:
            raise GoProError(f"cannot reach camera at {self.base_url}: {exc}") from exc
        if response.status_code != 200:
            raise GoProError(f"{path} returned HTTP {response.status_code}")
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            return {}

    def enable_wired_control(self) -> None:
        """Required once per USB session before other endpoints respond."""
        self._get("/gopro/camera/control/wired_usb", params={"p": 1})

    def exit_webcam(self) -> None:
        """Leave webcam mode, which otherwise blocks recording to the SD card.

        Harmless on cameras that are not in webcam mode.
        """
        try:
            self._get("/gopro/webcam/exit")
        except GoProError:
            pass

    def connect(self) -> str:
        """Fetch camera identity; raises GoProError if unreachable."""
        if self.wired:
            self.enable_wired_control()
            self.exit_webcam()
        self.info = self._get("/gopro/camera/info")
        model = self.info.get("model_name", "GoPro")
        serial = self.info.get("serial_number", "?")
        firmware = self.info.get("firmware_version", "?")
        return f"{model} (SN {serial}, fw {firmware})"

    def keep_alive(self) -> None:
        """Camera drops its Wi-Fi after ~1 min idle; call this periodically."""
        try:
            self._get("/gopro/camera/keep_alive")
        except GoProError:
            pass

    def start_recording(self) -> None:
        self._get("/gopro/camera/shutter/start")

    def stop_recording(self) -> None:
        self._get("/gopro/camera/shutter/stop")

    def is_recording(self) -> bool:
        state = self._get("/gopro/camera/state")
        return bool(state.get("status", {}).get(str(STATUS_ENCODING), 0))

    def last_captured(self) -> str:
        """Filename of the most recent capture, for tying video to the XDF."""
        media = self._get("/gopro/media/last_captured")
        folder = media.get("d", "")
        name = media.get("n", "")
        return f"{folder}/{name}" if folder and name else name or "unknown"

    @property
    def label(self) -> str:
        model = self.info.get("model_name", "GoPro")
        serial = self.info.get("serial_number", "?")
        return f"{model}/{str(serial)[-4:]}"

    def set_wired_control(self, enabled: bool) -> None:
        """Toggle USB control. Disabling it also stops the HTTP API responding."""
        self._get("/gopro/camera/control/wired_usb", params={"p": 1 if enabled else 0})

    def webcam_start_auto(
        self, port: int | None = None, resolution: int | None = None, fov: int | None = None
    ) -> dict:
        """Start webcam mode, trying richer parameter sets before simpler ones.

        Firmware varies in which query parameters it accepts and answers with
        HTTP 500 for ones it does not, so fall back until one is accepted.
        Returns the variant that worked and the port the camera will stream to.
        """
        variants: list[tuple[str, dict]] = []
        if port is not None:
            full: dict = {"port": port, "protocol": "TS"}
            if resolution is not None:
                full["res"] = resolution
            if fov is not None:
                full["fov"] = fov
            if len(full) > 2:
                variants.append(("res/fov/port/protocol", full))
            variants.append(("port+protocol", {"port": port, "protocol": "TS"}))
            variants.append(("port only", {"port": port}))
        variants.append(("protocol only", {"protocol": "TS"}))
        variants.append(("no parameters", {}))

        failures = []
        for label, params in variants:
            try:
                self._get("/gopro/webcam/start", params=params or None)
                return {
                    "variant": label,
                    "params": params,
                    "port": int(params.get("port", 8554)),
                }
            except GoProError as exc:
                failures.append(f"{label}: {exc}")
        raise GoProError("every webcam/start variant failed:\n      " + "\n      ".join(failures))

    def webcam_start(self, port: int = 8554, resolution: int | None = None, fov: int | None = None) -> None:
        """Stream MPEG-TS over the USB link to this host at `port`.

        Each camera has its own USB subnet, so give each one a distinct port and
        several cameras can stream at once without the desktop utility.
        """
        params: dict = {"port": port, "protocol": "TS"}
        if resolution is not None:
            params["res"] = resolution
        if fov is not None:
            params["fov"] = fov
        self._get("/gopro/webcam/start", params=params)

    def webcam_stop(self) -> None:
        self._get("/gopro/webcam/stop")

    def webcam_status(self) -> dict:
        return self._get("/gopro/webcam/status")

    def raw_status(self) -> dict:
        return self._get("/gopro/camera/state").get("status", {})

    def status_summary(self) -> str:
        try:
            state = self._get("/gopro/camera/state").get("status", {})
        except GoProError as exc:
            return f"state unavailable ({exc})"
        recording = "RECORDING" if state.get(str(STATUS_ENCODING)) else "idle"
        busy = " busy" if state.get(str(STATUS_BUSY)) else ""
        return f"{recording}{busy}"

    def set_date_time(self, when=None) -> None:
        """Coarse clock set (1 s resolution). Not a substitute for a sync flash."""
        from datetime import datetime

        when = when or datetime.now()
        offset_min = 0
        local = when.astimezone()
        if local.utcoffset() is not None:
            offset_min = int(local.utcoffset().total_seconds() // 60)
        self._get(
            "/gopro/camera/set_date_time",
            params={
                "date": when.strftime("%Y_%m_%d"),
                "time": when.strftime("%H_%M_%S"),
                "tzone": offset_min,
                "dst": 0,
            },
        )


def _diagnose() -> int:
    """Print what the USB scan sees, step by step, so failures are explainable."""
    print("Host IPv4 addresses:")
    addresses = _host_addresses()
    for addr in addresses:
        mark = "  <- GoPro-shaped" if USB_IFACE_RE.match(addr) else ""
        print(f"  {addr}{mark}")
    if not addresses:
        print("  (none found)")

    gopro_ifaces = [a for a in addresses if USB_IFACE_RE.match(a)]
    if not gopro_ifaces:
        print(
            "\nNo 172.2X.1YZ.* adapter found. Either no camera is attached over USB,\n"
            "or adapter enumeration is incomplete - install psutil for a reliable scan:\n"
            "    pip install psutil"
        )
        return 1

    print(f"\nProbing {len(gopro_ifaces)} candidate camera(s)...")
    cameras = discover_usb_cameras()
    if not cameras:
        print(
            "Adapters exist but no camera answered. Close the GoPro Webcam Utility -\n"
            "it holds the camera in webcam mode - then try again."
        )
        return 1

    print(f"\nFound {len(cameras)} camera(s):")
    for camera in cameras:
        print(f"  {camera.label:<18} {camera.base_url:<28} {camera.status_summary()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_diagnose())
