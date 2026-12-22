# LiveLSLVideoStreams

Self-contained application code for recording four GoPros, Neon scene/gaze, and
Cyton/other LSL streams, with live preview, flash-based video synchronization,
combined video export, and synchronized video-frame XDF export.
The combined video automatically includes a scrolling EEG, accelerometer, and
gaze data panel alongside the camera tiles when those streams were recorded.

## Start recording

### Main setup: Wireless Raspberry Pi camera nodes + per-node GPIO LED sync

Each GoPro is recorded locally by its own Raspberry Pi over USB, with a tiny
GPIO-driven sync LED (GPIO17 / Pin 11, routed to a corner of the camera's lens
bezel via a 1 mm optical fiber or mini shroud) that blinks a coded 3-pulse
sequence automatically on start, after any camera restart, and every 15 minutes.
**No screen flash is needed** for the room cameras.

1. Power the camera nodes and open Neon Companion on the recording Wi-Fi.
2. Double-click **Start Recording (Camera Nodes).bat**. The laptop shows live
   previews, logs Cyton/LSL streams and clock offsets, and records Neon. Click
   **BLINK NODE LEDS** anytime if you want an extra on-demand burst (for
   example while the Neon wearer glances briefly at Node 1's LED).
3. Press **Stop** in the live view.
4. Double-click **Collect Camera Videos.bat** to download the node recordings,
   remux without re-encoding, automatically calibrate from each node's LED
   timestamps, and export `sync_streams.xdf` and `combined.mp4`.
5. To put the Neon phone's own full recording on the session clock afterwards,
   drag its folder onto **Sync Neon Recording.bat** (see [docs/SESSION_README.md](docs/SESSION_README.md)).

Setup, GPIO LED wiring, and network: [docs/PI_NODE_SETUP.md](docs/PI_NODE_SETUP.md).
Quick visual overview: [docs/overview.pptx](docs/overview.pptx).

### Desk / wired USB fallback (screen flash)

With GoPros plugged directly into the laptop over USB instead of Raspberry Pi
nodes, double-click **Start Recording.bat**, point every camera at the laptop
screen and press **SYNC FLASH** while recording, then press **Stop** and wait
for automatic calibration and exports to finish.

New sessions save under **LiveLSLVideoStreams/recordings/**. Existing recordings
in the parent folder remain there. The app accepts `--out-dir` to use another
destination. Launch this folder's batch file to use this packaged copy.

## Folder layout

```text
LiveLSLVideoStreams/
  Start Recording.bat
  Start Recording (Camera Nodes).bat
  Collect Camera Videos.bat
  Sync Neon Recording.bat
  Check Neon Connection.bat
  neon_connection.json
  gopro_nodes.json               Raspberry Pi camera node addresses
  pi_node/                       Pi service file and requirements
  cad/                           3D-printable Pi 5 + GoPro mount, STLs, and build script
  docs/                          overview.pptx, setup guides, and hardware shopping list
  scripts/                       Python code and tests/
  recordings/
    YYYY-MM-DD_HH-MM-SS_..._session/
      combined.mp4
      combined.frames.csv
      sync_streams.xdf
      sync_streams.json
      sync_diagnostics/          Flash traces and sync_calibration.json
      neon_companion/            Neon phone recording on the session clock (neon_sync.py)
      raw/
        session.json
        streams.xdf
        GoPro_*.mp4
        nodes/                   Camera node recordings, copied unchanged
        Neon_Scene.mp4
        Neon_Scene_Gaze.mp4
        *.frames.csv
```

Synced XDFs are created after successful calibration. Repeated exports keep their
numbered filenames. Optional individual aligned GoPro copies also go in `raw/`.
Keep the whole session folder to retain source data and enable re-exporting.

Run commands from this folder as `python scripts/record_session.py ...`. Export
and calibration commands take the timestamped session folder. They also support
older sessions whose files are all at the top level. To reorganize an older
completed session without re-encoding or changing data:

```powershell
python scripts/session_layout.py recordings/SESSION_FOLDER
```

Source-video paths in `raw/session.json` are relative to `raw/`; combined and
synced export paths are relative to the timestamped session folder. Older
manifests/calibration reports retain their original basenames when moved; the
tools resolve these in the new locations.

## Ethernet without internet

The devices can record on an isolated local network. With only a switch, set
static addresses on the laptop and phone, or add a local router for DHCP.
Follow [docs/OFFLINE_NETWORK.md](docs/OFFLINE_NETWORK.md). Save the phone's IP in
`neon_connection.json`; the normal recording launcher reads it automatically.
Double-click **Check Neon Connection.bat** to test scene and gaze reception.

## Install on another Windows computer

Copy this entire folder. Install Python **3.11 or newer** with Python on PATH
(tested here with Python 3.13), then open PowerShell in this folder and run:

```powershell
python -m pip install -r requirements-session.txt
```

Double-click **Start Recording.bat** after installation. The Python dependencies
are installed by pip; no scripts or application binaries from the parent folder
are required. Device setup is still required: connect the GoPros, run Neon
Companion, and either publish Cyton streams from OpenBCI GUI or use the direct
BrainFlow option. See [docs/SESSION_README.md](docs/SESSION_README.md) for device setup,
recording controls, command-line options, synchronization limits, and recovery.

## Included code

All Python files below are in `scripts/`. The editable `neon_connection.json`
stays next to the launchers.

- `record_session.py`: acquisition, live view, recording controls, automatic exports.
- `neon_connection.py`, `neon_connection.json`, `check_neon_connection.py`:
  saved local connection settings and a scene/gaze connection check.
- `gopro_control.py`, `gopro_lsl.py`: GoPro discovery, control, and video transport.
- `xdf_writer.py`: XDF recording.
- `session_layout.py`: shared paths and completed-session organization.
- `calibrate_sync.py`, `video_sync.py`, `sync_xdf.py`, `combine_videos.py`:
  flash calibration, corrected frame timing, XDF export, and split-screen export.
- `lsl_video_panel.py`: recorded EEG, accelerometer, and gaze charts synchronized
  to combined-video playback using recorded clocks and Neon scene anchors.
- `gopro_node.py`, `ts_frames.py`: Raspberry Pi camera node (runs on the Pi) and its
  MPEG-TS frame indexer. `node_client.py`: the laptop side of the node API.
- `ingest_nodes.py`: collect node recordings, remux without re-encoding, put frames
  on the session clock, then export. `clock_fit.py`: robust clock-offset smoothing.
- `neon_sync.py`: map the Neon Companion's own recording onto the session clock.
- `benchmark_viewer.py`: synthetic live-viewer throughput benchmark.
- `scripts/tests/`: automated checks for recording, calibration, video export, and XDF preservation.

## Check without devices

From this folder:

```powershell
python scripts/record_session.py --simulate --view --duration 15 --record-gaze-overlay
python -m unittest discover -s scripts/tests -t scripts
```

The simulation creates synthetic recordings; it does not connect to the cameras,
Neon, or Cyton. The tests use temporary files and local test LSL streams.
