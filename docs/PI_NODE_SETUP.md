# Wireless camera nodes (Raspberry Pi + GoPro)

Each GoPro gets its own Raspberry Pi 5. The Pi records the camera's webcam
stream on its own SD card and joins the recording Wi-Fi. The laptop only shows
a preview, logs clock measurements, and collects the videos after the session.
A Wi-Fi drop therefore pauses the preview but never the recording. Visual overview:
[overview.pptx](overview.pptx). Shopping list:
[HARDWARE_SHOPPING_LIST.md](HARDWARE_SHOPPING_LIST.md). 3D-printable case and mount:
[cad/README.md](../cad/README.md).

## What a node does

- Saves the GoPro's H.264/MPEG-TS stream **byte for byte** (no re-encoding) in
  30-minute segments. Files are flushed to the card every second, so a power
  loss costs at most about a second, and the format stays readable when cut off.
- Writes `frames.csv`: one row per frame with the camera's own frame clock (PTS)
  and the arrival time on the Pi's clock. The same values go to an LSL stream
  `GoProNode_<name>_Frames`, which the laptop records with LSL clock offsets.
- Forwards the same packets to the laptop for the live view.
- Restarts webcam mode if the camera is silent for 10 s, stops by itself after
  8 hours or below 2 GB free, and logs every such event in `node.json`.
- Drives a **per-node GPIO sync LED** (`--led-gpio 17`, physical Pin 11 beside
  GND Pin 9) that automatically blinks a non-periodic 3-pulse burst
  (`180 / 240 / 300 ms`) 3 s after frames begin, after any camera restart, and
  every 15 minutes (`--led-interval 900`), plus on demand via `POST /blink`
  (**BLINK NODE LEDS** in the laptop live view). Every LED edge is stamped in
  microseconds on the Pi's own clock in `node.json` — eliminating laptop LCD
  display lag and removing the need to aim room cameras at a flashing screen.

## Wiring one node

```text
power bank ─┬─ USB-C ─────────────► Raspberry Pi 5
            └─ USB ───────────────► powered USB hub (power input)
Raspberry Pi USB-A ───────────────► hub
hub port ─────────────────────────► GoPro HERO13 USB-C (battery removed)

Raspberry Pi Pin 11 (GPIO17) ──[ 330 Ω ]──► 3 mm visible LED (+) ──► Pin 9 (GND)
                                                │ (optional 1 mm PMMA optical fiber)
                                                ▼
                                     top corner of GoPro lens bezel
```

- **Why visible (red/green/white), not IR:** stock GoPro HERO13 lenses have an
  IR-cut filter that blocks 850/940 nm LEDs. A dim red or green LED coupled into
  a 1 mm black-jacketed PMMA optical fiber (or tiny hooded LED right at the lens
  corner) keeps stray light out of the hospital room while giving high contrast
  in a fixed ~15×15 px corner patch.
- **Electrical safety:** 3.3 V GPIO through a 330 Ω resistor draws only ~2–4 mA
  (well under the Pi's 16 mA/pin limit). On Raspberry Pi 5 / Bookworm, install
  `python3-lgpio` (or `pip install lgpio` — legacy `RPi.GPIO` does not support
  the Pi 5 RP1 chip).
- **Fixed corner ROI (optional):** once the fiber/shroud is mounted, you can set
  `"led_roi": [x, y, w, h]` per node in `gopro_nodes.json` (or `--led-roi` on
  the Pi) to skip automatic LED search completely. Without it, `calibrate_sync.py`
  automatically locates the pulsing corner LED.

The Pi's own USB ports supply only 0.6 A on a power bank (1.6 A with
`usb_max_current_enable=1` in `/boot/firmware/config.txt`). GoPro asks for a
5 V / 2 A supply on external power, but one report measured about 0.5 A from a
Pi port. **Measure before choosing**: put a USB power meter in the GoPro cable,
run a 5-hour test, and check for any "not enough power" warning. If the Pi alone
is enough, the hub can be skipped. Never use a Y-cable that joins the battery's
and the Pi's power lines.

GoPro settings for long sessions: update the firmware (webcam mode fails on
HERO13 firmware 01.10.00), remove the battery, turn off GPS, voice control and
HyperSmooth, leave air around the camera, and if the camera has
*Connections > USB Connection*, choose **GoPro Connect** rather than MTP.

## Set up each Pi (once)

1. Use Raspberry Pi Imager to write **Raspberry Pi OS Lite (64-bit)**. In its
   settings, set the hostname (`cam1` … `cam4`), user `pi`, enable SSH, and
   enter the recording router's Wi-Fi name and password.
2. Copy this whole folder to `/home/pi/LiveLSLVideoStreams` (USB stick, `scp`,
   or `git clone`), then:

   ```bash
   cd ~/LiveLSLVideoStreams
   python3 -m venv .venv
   .venv/bin/pip install -r pi_node/requirements-node.txt
   .venv/bin/python -c "import pylsl; print(pylsl.library_version())"
   ```

   If the last line fails, liblsl is missing for this Pi. The node still records
   and the laptop's clock pings still time the frames; to add the LSL stream,
   install liblsl's arm64 package from its GitHub releases or build it from source.
3. Connect the GoPro and turn it on. `.venv/bin/python scripts/gopro_control.py`
   must list the camera.
4. Try the node by hand: `.venv/bin/python scripts/gopro_node.py --name cam1`.
   From the laptop, `http://<pi address>:8000/status` shows `"state": "idle"`.
5. Start it at boot: copy `pi_node/gopro-node.service` to
   `/etc/systemd/system/`, set `--name` (and paths if not `/home/pi`), then
   `sudo systemctl daemon-reload && sudo systemctl enable --now gopro-node`.
   `journalctl -u gopro-node -f` shows its log.

Without a camera, `gopro_node.py --simulate some_video.ts` replays a saved
MPEG-TS file instead, which is useful for testing the network and laptop.

## Network

Use a dedicated Wi-Fi router with **no internet connection**; no modem is needed.
**Ask hospital IT first**: many hospitals forbid personal access points, and some
systems automatically disconnect unknown ones, which would look like random dropouts.

- 5 GHz on a **fixed channel 36–48** (avoid DFS channels: radar detection can
  force a 30-minute channel change), 40 or 80 MHz wide. Use a Wi-Fi analyzer app
  in the actual room to pick a channel the hospital network is not using.
- Turn **off** client/AP isolation. Reserve addresses (DHCP reservations) for
  each Pi and the Neon phone, and put the Pi addresses in `gopro_nodes.json`.
- Connect the laptop to the router by **Ethernet**. Set that Windows network to
  *Private*, and allow Python through Windows Firewall (the previews arrive as
  UDP on ports 8554–8557 by default).
- LSL discovery over Wi-Fi is more reliable with the nodes listed explicitly.
  Create `lsl_api.cfg` in this folder on the laptop:

  ```ini
  [lab]
  KnownPeers = {192.168.50.11, 192.168.50.12, 192.168.50.13, 192.168.50.14}
  ```

## A recording session

1. Power the nodes and wait about a minute for them to start.
2. Double-click **Start Recording (Camera Nodes).bat**. Each camera tile shows
   "Preview (recording on node)"; the status lines show the frame rate and size
   saved on each node. A node that is not reachable yet is retried every few
   seconds.
3. Each node automatically blinks its GPIO LED 3 s after recording starts, after
   any camera restart, and every 15 minutes — no screen flash is required for
   the room cameras. Click **BLINK NODE LEDS** anytime for an extra manual burst
   (if you want optical verification of Neon's scene offset too, set
   `"neon_reference": true` on one node in `gopro_nodes.json` and have the
   wearer glance at that node's LED during a burst; otherwise Neon stays
   drift-synced via `Neon_ClockOffset`).
4. Press **Stop**. The laptop stops the nodes, saves the session, and reminds you
   that the camera videos are still on the nodes.
5. Double-click **Collect Camera Videos.bat** (on wall power for long sessions).
   It downloads each node's recording (resuming interrupted downloads), joins the
   segments into `raw/GoPro_<n>_<node>.mp4` **without re-encoding**, assigns
   session timestamps, maps each node's `led_flashes` onto the session clock,
   then runs automatic multi-burst LED calibration, `sync_streams.xdf`, and
   `combined.mp4`. With 4 cameras, a 5-hour session is roughly 50 GB to
   download; copying the SD cards instead is also supported:

   ```powershell
   python scripts/ingest_nodes.py recordings\SESSION --from-dir E:\gopro_node_recordings
   ```

If a Stop request never reached a node, ingest stops that recording first. If a
node was still recording an earlier session when a new one starts, the laptop
stops the old recording (kept on the node) and notes it in the manifest.

## How frames get session timestamps

1. **Camera clock.** Each frame's PTS is the camera's own 90 kHz frame clock, so frame
   spacing is exact even when packets arrive in bursts.
2. **Pi clock.** The arrival times give the camera-to-Pi relation. Ingest uses a
   drift-aware minimum-delay envelope (15-second block minima smoothed with a
   Theil–Sen detrended running median on long recordings), removing Pi scheduling
   jitter and rejecting multi-second USB/encoder buffering surges while tracking
   slow crystal drift.
3. **Laptop clock.** LSL measures the Pi-to-laptop clock offset every 5 s (stored
   using the standard XDF sender-clock convention so `pyxdf`, MNE, and EEGLAB
   synchronize directly); the laptop also probes each node every 10 s using a
   lightweight UDP clock echo on port 8000 (falling back to HTTP `/clock`).
   Ingest rejects high-RTT Wi-Fi spikes, fits a Theil–Sen linear drift trend plus
   running median, and extrapolates linearly along the drift slope outside the
   measured span. LSL/UDP probes reach about 1–2 ms typical accuracy on Wi-Fi;
   one frame at 30 fps is 33.3 ms.

The remaining constant delay between exposure and arrival on the Pi (camera
encoding and USB, roughly 200 ms) is measured directly by each node's **GPIO
sync LED** (microsecond hardware trigger, zero laptop LCD display lag). Because
each node blinks automatically at start, after any camera restart, and every 15
minutes, `calibrate_sync.py` fits every burst (`piecewise_bursts`) and verifies
exposure stability across the whole session. Screen-flash calibration remains
supported as a fallback when LEDs are disabled (`--no-led`). Each video's
`timing` entry in `raw/session.json` reports the clock source, drift in ppm,
RTT filtering, arrival jitter, camera restarts, and any unmatched packets.

## Files

| Where | Contents |
| --- | --- |
| Node: `~/gopro_node_recordings/<session>_<node>/` | `stream_0001.ts` …, `frames.csv`, `node.json` (camera, events, stream statistics) |
| Session: `raw/nodes/<session>_<node>/` | The copied node files, unchanged |
| Session: `raw/GoPro_<n>_<node>.mp4` + `.frames.csv` | Remuxed video and per-frame session timestamps, camera PTS and node clock |
| Session: `raw/session.json` | `gopro_nodes` (start/stop results), `videos[].timing`, ingest failures |

Node recordings are never deleted automatically. Clear old ones from the cards
after they are safely collected.

## Troubleshooting

- **"Waiting for node …"**: the laptop cannot reach the node's HTTP port. Check
  the Pi has joined the Wi-Fi, its reserved address, and `systemctl status gopro-node`.
- **"Preview stalled; node keeps recording"**: Wi-Fi trouble between that node
  and the laptop. The recording on the node is unaffected.
- **Ingest: "no node clock measurements"**: neither LSL offsets nor HTTP pings
  reached the laptop during the session, so frames cannot be placed on its clock.
- **`stall` events in `node.json`**: the camera stopped sending; the node
  restarted webcam mode. Check power and temperature.
