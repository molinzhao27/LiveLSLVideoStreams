# Wireless camera nodes (Raspberry Pi + GoPro)

Each GoPro gets its own Raspberry Pi 5. The Pi records the camera's webcam
stream on its own SD card and joins the recording Wi-Fi. The laptop only shows
a preview, logs clock measurements, and collects the videos after the session.
A Wi-Fi drop therefore pauses the preview but never the recording. Diagrams:
[docs/data_flow.pptx](docs/data_flow.pptx). Shopping list:
[docs/HARDWARE_SHOPPING_LIST.md](docs/HARDWARE_SHOPPING_LIST.md).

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

## Wiring one node

```text
power bank ─┬─ USB-C ─────────────► Raspberry Pi 5
            └─ USB ───────────────► powered USB hub (power input)
Raspberry Pi USB-A ───────────────► hub
hub port ─────────────────────────► GoPro HERO13 USB-C (battery removed)
```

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
3. Press **SYNC FLASH** with every camera and Neon seeing the screen. For long
   sessions, repeat it every 30–60 minutes.
4. Press **Stop**. The laptop stops the nodes, saves the session, and reminds you
   that the camera videos are still on the nodes.
5. Double-click **Collect Camera Videos.bat** (on wall power for long sessions).
   It downloads each node's recording (resuming interrupted downloads), joins the
   segments into `raw/GoPro_<n>_<node>.mp4` **without re-encoding**, assigns
   session timestamps, then runs calibration, the synced XDF and the combined
   video exactly as a normal session would. With 4 cameras, a 5-hour session is
   roughly 50 GB to download; copying the SD cards instead is also supported:

   ```powershell
   python scripts/ingest_nodes.py recordings\SESSION --from-dir E:\gopro_node_recordings
   ```

If a Stop request never reached a node, ingest stops that recording first. If a
node was still recording an earlier session when a new one starts, the laptop
stops the old recording (kept on the node) and notes it in the manifest.

## How frames get session timestamps

1. **Camera clock.** Each frame's PTS is the camera's own frame clock, so frame
   spacing is exact even when packets arrive in bursts.
2. **Pi clock.** The arrival times give the camera-to-Pi relation. Ingest uses the
   minimum-delay envelope over 5-second windows, removing the Pi's scheduling jitter.
3. **Laptop clock.** LSL measures the Pi-to-laptop clock offset every 5 s; the
   laptop also pings each node over HTTP every 10 s as a fallback. Ingest removes
   the drift trend, takes a running median (robust to Wi-Fi spikes), and maps
   every frame onto the session clock. LSL quotes about 2 ms typical accuracy
   on Wi-Fi; one frame at 30 fps is 33 ms.

The remaining constant delay between exposure and arrival on the Pi (camera
encoding and USB, roughly 200 ms) is what **SYNC FLASH** calibration measures.
Each video's `timing` entry in `raw/session.json` reports the clock source, the
drift in ppm, the arrival jitter, camera restarts, and any unmatched packets.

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
