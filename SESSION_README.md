# Unified acquisition

Double-click **`Start Recording.bat`** to open PowerShell and launch recording
with the live view and saved Neon gaze overlay. It runs from this folder and keeps
PowerShell open so you can see saved-file locations or errors. Use **Stop** in the
live view and wait for calibration/exports to finish before closing PowerShell.
Sessions with **SYNC FLASH** automatically attempt the calibrated video/XDF exports.

Run from this folder with Python 3.11 or newer:

```powershell
python -m pip install -r requirements-session.txt
python scripts/record_session.py --view
```

This is the single entry point for acquisition, LSL publication, recording and
preview. Keep `gopro_control.py`, `gopro_lsl.py`, `xdf_writer.py`,
`combine_videos.py`, `calibrate_sync.py`, `sync_xdf.py`, `video_sync.py`,
`lsl_video_panel.py`, `live_view.py`, `session_layout.py`, and `session_lock.py` beside it.
The original scripts still work independently. Do not run their GoPro capture
or control functions concurrently with this program.

The window shows **four GoPros, Neon scene video with a red gaze circle, Neon gaze
coordinates, and a selectable LSL trace panel**. Click **Next LSL** to switch
between EEG, accelerometer, analog, and other numeric streams. Each stream keeps
its own buffer, including outlets with the same name or source ID. Event buttons
publish LSL markers and forward them to Neon while
connected. Close the window, click Stop, or press Ctrl+C to finalize recordings.
Omit `--view` to record without a window. Neon and LSL recording begin on startup.
After you stop, the script automatically creates **`combined.mp4`**, one split-screen
video containing every camera that recorded frames, including Neon. Keep
`combine_videos.py` alongside `record_session.py` for this export.
An additional **LSL data** tile plays recorded EEG, accelerometer, and gaze traces
on the same timeline. With two GoPros and Neon this fills the fourth tile; with
four GoPros and Neon it fills the sixth tile. This is part of the saved MP4, so
ordinary video playback/pausing/seeking keeps the charts with the camera images.

The panel shows the first eight EEG channels, accelerometer X/Y/Z, and gaze X/Y,
with four seconds of scrolling history. Traces are centered and scaled separately
per channel for visibility; each scale appears at the right. The panel uses a
pure white background, pure black traces and labels, and red vertical lines for
recorded events. Event lines use recorded LSL clock corrections and scroll with
the traces; future events are not shown. Camera headers and letterboxing are pure black.
Missing streams and stale/invalid samples are labeled; gaps are not connected.
No waveform filtering, data resampling, or XDF modification is performed.

EEG and accelerometer use recorded LSL clock corrections without an additional
device-delay adjustment. New sessions store XDF clock-offset collection times on
the sender's clock (matching LabRecorder, `pyxdf`, MNE, and EEGLAB); the panel
and node ingest also auto-detect legacy sessions whose collection times were
stored on the PC clock. Small overlapping chunk timestamps are drawn in
timestamp order, preserving the original sample index in the export CSV. For
local Neon gaze with source-phone timestamps, the display maps the phone clock
through `Neon_ClockOffset` (when recorded) and the calibrated scene's flash
anchors. Otherwise it prefers native LSL gaze and its recorded clock corrections.
These are display mappings; the original and synchronized XDFs remain unchanged.

`combined.frames.csv` includes source stream ID, original sample index, and mapped
sample timestamp for EEG, accelerometer, and gaze at each output frame.
`raw/session.json` records selected streams, units, timing method, and missing data.
The panel never takes samples from later than the current video time. To change
the history length or produce a camera-only copy:

```powershell
python scripts/combine_videos.py recordings/SESSION_FOLDER --lsl-window 8
python scripts/combine_videos.py recordings/SESSION_FOLDER --no-lsl-panel
```

GoPro recording automatically starts together once **every detected camera** has
delivered a decodable frame. Four slots with only two detected cameras waits for
those two. If a detected camera never delivers frames, automatic start waits;
use START ALL to intentionally begin with available feeds or correct the camera.

## GoPro group controls and synchronization

**GoPros: START ALL** and **GoPros: STOP ALL** control local recording for all
connected GoPros together, while their live previews/frame-clock LSL streams
continue. Neon and the other LSL recordings continue until the session Stop
button/window close/Ctrl+C. These are PC webcam recording controls, not SD-card
shutter commands. Use `--manual-gopro-recording --view` to wait for the Start
button instead of automatic start. Each new start creates a separate clip set;
duplicate Start/Stop clicks have no effect.

Every clip set has a timestamped title, for example
`gopro_2026-09-21_14-30-00_123456`. All cameras share this title and the same
`start_lsl`/`stop_lsl` boundaries in `raw/session.json`. LSL events
`GOPRO_RECORDING_START <title>` and `GOPRO_RECORDING_STOP <title>` carry those
boundary timestamps. The same labels are also sent to the connected Neon device;
Neon's event timestamp is its receipt time, so use the XDF event for the exact
PC boundary. Neon only stores events in an active Companion recording.

```powershell
# Shared automatic start, live gaze overlay, annotated Neon video, aligned GoPro copies
python scripts/record_session.py --view --record-gaze-overlay --sync-gopro-videos

# Wait for the group Start button
python scripts/record_session.py --view --manual-gopro-recording --sync-gopro-videos
```

Raw GoPro MP4s can still have different playback lengths: the encoder writes one
frame per received frame at `--gopro-fps`, while each camera can have different
delays/drops. Common capture boundaries do not guarantee equal frame counts.
`--sync-gopro-videos` additionally creates `*_aligned.mp4` copies when the **whole
session exits**, using frame arrival timestamps and the shared clip interval.
All available camera copies in one clip set have identical frame count/playback
duration, rounded up to a whole frame. Missing intervals hold the most recent
frame; time before the first received frame is black. Their CSVs explicitly list
the source frame index (`-1` for black) and whether a frame was held. A camera with
zero saved frames cannot produce an aligned copy. Originals are retained.

Alignment/export takes additional encoding time after acquisition stops; wait for
`Saved session`. This is automatic **PC-timeline alignment**, not synchronization
of sensor exposure clocks. USB/network/decode latency still contributes error;
a visible synchronization event in all cameras is needed to measure that error.
Repeated aligned exports receive numbered filenames, just like combined exports.
Failed encoding attempts leave no published aligned-video/CSV pair.

## One combined video, including Neon

Every completed session automatically exports `combined.mp4` at 1920x1080/30 fps.
It includes only cameras with recorded frames: two GoPros plus Neon use three
tiles; four GoPros plus Neon use five tiles. The grid expands automatically and
letterboxes each image to preserve its aspect ratio. Annotated Neon replaces the
raw Neon tile when `--record-gaze-overlay` was used. Repeated GoPro clips share one
tile per camera across the full session. Periods before/after a recording or
between clips show `no recording`; gaps within a clip hold the last frame and
display its age when it exceeds a second. Original camera files are retained.

Neon is aligned on the same timeline as GoPro, using its saved LSL timestamps.
The CSV accompanying the mosaic maps each output frame/tile to its original file
and frame index. No audio is added. Use `--no-combined-video` to skip this export.
To combine an already completed session (existing outputs are never overwritten):

```powershell
python scripts/combine_videos.py recordings/SESSION_FOLDER
# Optional smaller export
python scripts/combine_videos.py recordings/SESSION_FOLDER --width 1280 --height 720 --fps 30
```

## Measured screen-flash synchronization (one-frame target)

Arrival timestamps include camera/link/decoder latency. USB-C transmitter/receiver
buffering can vary, so uncalibrated exports are explicitly labeled **arrival time**.
A common Start button and equal playback duration do not establish exposure sync.

1. Start acquisition and wait until all detected GoPros are recording. Point all
   GoPros and Neon at the same screen; keep the camera views steady during the burst.
2. Click **SYNC FLASH**. The screen produces three white pulses. Draw-completion
   timestamps and clip/burst IDs are saved in XDF and `raw/session.json`; matching event
   labels are forwarded to Neon. Acquisition continues independently of the display.
3. Complete and stop the session. If **SYNC FLASH** was pressed, calibration runs
   automatically after the original files finish saving. The detector searches for
   neighboring image patches that show the same complete three-flash sequence;
   weak background brightness changes are filtered relative to the strongest
   matching screen contrast before testing for competing timing patterns;
   no screen-selection dialog is needed. Each recorded GoPro clip needs a visible
   complete burst while it is recording. All feeds must pass the one-frame checks.
4. Successful calibration automatically exports **`sync_streams.xdf`** and the
   flash-corrected **`combined.mp4`** (unless `--no-combined-video` was specified).
   Optional `--sync-gopro-videos` copies also use the calibration. If detection is
   ambiguous or fails validation, the console and session manifest explain why;
   the original recordings and arrival-time combined export remain available,
   and no synchronized XDF is produced. Sessions without flashes retain their
   existing arrival-time export behavior.

For an existing recording, run these commands. `--auto` detects the screen; omit
it to select the flashing screen patch manually if automatic detection failed.
The tool uses two flashes for an offset and holds the third out for a check.

```powershell
python scripts/calibrate_sync.py recordings/SESSION_FOLDER --auto
python scripts/sync_xdf.py recordings/SESSION_FOLDER
python scripts/combine_videos.py recordings/SESSION_FOLDER --require-calibration
```

If `sync_diagnostics/sync_calibration.json` already exists, skip the calibration command. Exports
never overwrite earlier XDFs or combined videos; repeats receive numbered names.

`sync_streams.xdf` retains **all original streams**, changing only video-frame
timestamps and their header/footer metadata. GoPro clip clocks, continuous GoPro
frame clocks, Neon scene, and Neon scene-with-gaze frame clocks use the same
corrections as the combined video. EEG/Cyton, standalone gaze, events, status,
and all their LSL clock-offset chunks are copied unchanged. It contains frame
indices and timing; the actual video images remain in the MP4 files. Keep the
session folder together. `sync_streams.json` records the source hash, calibration,
affected stream IDs, and limitations; provenance is also embedded in video headers.
Continuous GoPro frame clocks interpolate corrections across gaps between clips
and hold the nearest correction before/after recorded clips, explicitly reported
as extrapolation. Original timestamps and files remain in `raw/streams.xdf` and CSVs.

The tool writes `sync_diagnostics/sync_calibration.json` only if all selected sources pass the
one-frame test, including the cross-camera spread on the third flash. At 30 fps,
one frame is approximately 33.3 ms. The annotated Neon copy uses the raw Neon
calibration because their frame indices/timestamps correspond. Ambiguous patterns,
poor contrast, missing flashes, or excessive measured disagreement fail explicitly.
New calibrations interpolate both rising (ON) and falling (OFF) brightness-threshold
crossings between adjacent frames (canceling symmetric threshold/gamma bias),
storing their fractional positions instead of rounding to frame boundaries. On
Windows, **SYNC FLASH** flushes against DWM VSync (`DwmFlush`) before stamping
and uses non-periodic pulse widths to prevent alias matches. For Neon, valid
source-phone timestamps are drift-corrected with `Neon_ClockOffset` (when
recorded) before flash anchoring, so multi-hour sessions follow phone crystal
drift. GoPro uses its saved camera-PTS/node clock (in node mode) or PC arrival
clock (in direct USB mode). When multiple complete flash bursts occur in a
recording, automatic calibration calibrates every detected burst
(`piecewise_bursts`), validates cross-camera spread on each burst, and reports
any measured latency shift across the session. Existing whole-frame and
single-burst calibrations remain readable without modification.
`--max-delay` on `calibrate_sync.py` changes the search range (default 10 seconds).
The detector checks measured ON/OFF pulse durations to distinguish the flashes
from the bright preview returning afterward. Only candidates within the one-frame
limit count as competing matches. Calibration failures identify the affected video;
brightness traces and the selected screen rectangle are saved in `sync_diagnostics`
for inspection. For repeatable selection, `--roi-config ROIS.json` accepts a JSON
object mapping each original video filename to `[x, y, width, height]` in original
image pixels. Select an unobstructed patch inside the flashing screen, avoiding
reflections, borders, and hands.

This automatic calibration checks the **first complete flash burst in each recording**.
It applies a fixed measured offset; it cannot guarantee one-frame alignment later
if buffering delay/drift changes. The report states this scope. The screen timestamps
are software draw times, not measured photons. For EEG-to-video exposure validation,
a photodiode/hardware reference recorded by the acquisition system would be needed.
LSL handles host-clock offsets; device latency still needs measurement, as described
in the [LSL synchronization documentation](https://labstreaminglayer.readthedocs.io/info/time_synchronization.html).

For manually checked start/end/periodic matches, `video_sync.py` lists recorded flash
IDs and adds explicit frame correspondences. The default manual model interpolates
measured offsets between anchors; outside their span it holds the closest measured
offset. Original timestamps are preserved. Add at least two matches per original
video; these manual matches do not establish independent validation by themselves.
Adding a manual match switches that video's model to piecewise correction and
clears its previous automatic validation, including the session-wide spread
claim. Contradictory matches are rejected before changing the calibration file.

```powershell
python scripts/video_sync.py recordings/SESSION_FOLDER
python scripts/video_sync.py recordings/SESSION_FOLDER --video GoPro_1_CLIP.mp4 --frame 123 --burst BURST_ID --phase ON_1
```

Calibrated mosaic tiles say **flash-corrected**; their measurement reports are saved
in `raw/session.json`. Previously generated `_aligned.mp4`/`combined.mp4` files do not
change retrospectively; rerun the compositor after calibration. Old sessions without
recorded flashes cannot be calibrated automatically by this protocol.

## Devices

- **GoPros:** Connect powered USB data cables/hub and turn cameras on. Close
  GoPro Webcam Utility. The script discovers cameras via their USB network
  adapters and sorts them by serial number. Four preview slots are the default;
  testing with two connected cameras works, with two empty slots. Camera serials
  and URLs are stored in `raw/session.json` to identify each file. More than four
  cameras can be shown using `--gopro-count`. Cameras are discovered at startup;
  restart to add a camera connected later. Allow Python inbound UDP on the USB
  network interfaces if required by Windows Firewall.
- **Offline Ethernet:** Internet is not required for streaming or local exports.
  A switch-only setup needs static IP addresses on both phone and laptop, or a
  local DHCP router. See [OFFLINE_NETWORK.md](OFFLINE_NETWORK.md). The packaged
  `neon_connection.json` saves the phone IP for the double-click launcher;
  **Check Neon Connection.bat** tests scene and gaze without recording.
- **Neon:** Open Companion with the glasses connected, on the same network as
  the PC. Discovery is automatic, or set `--neon-address 192.168.1.42`. By default,
  the program starts a Companion recording and stops/saves that recording on
  exit, in addition to saving received scene video and gaze locally. Configure
  wearer/workspace/template requirements in Companion first. Use
  `--no-neon-recording` if managing the Companion recording yourself; this still
  saves the received scene video and gaze on the PC. A failed start is reported
  as an error and does not stop an already-running phone recording.
- **Cyton, existing setup:** Start the board in OpenBCI GUI and enable each desired
  LSL output (EEG, accelerometer, and any other outputs you use). The program
  records **all advertised streams and every channel**, including non-EEG streams.
  These streams are already live on LSL; the program subscribes without duplicating
  their outlets. It also records other external
  LSL streams, including event markers and any existing Neon relay. Discovery
  continues during the session so late streams are picked up.
- **Cyton, direct connection:** Use `--cyton-port COM3` (substitute your dongle's
  COM port) to acquire/publish EEG through BrainFlow. Close the board connection
  in OpenBCI GUI first. The default board ID is 0 (Cyton); use `--board-id 2` for
  Cyton with Daisy. Direct acquisition publishes and records `Cyton_EEG`,
  `Cyton_Accel`, `Cyton_Analog`, `Cyton_Other`, `Cyton_Package`, `Cyton_Timestamp`,
  `Cyton_Markers`, and `Cyton_Raw`, using the channel groups in the board description.
  `Cyton_Raw` includes every BrainFlow row. Auxiliary values depend on the board's
  current mode; publishing a channel does not enable a different hardware mode.
  ECG/EMG/EOG row aliases are not duplicated as additional physical sensors.
  GUI-derived outputs such as processed band power still require the GUI to publish
  them; direct acquisition does not fabricate them.

```powershell
# Direct Cyton, explicit Neon address, all GoPros, live view
python scripts/record_session.py --view --cyton-port COM3 --neon-address 192.168.1.42 --label pilot01

# Record without preview; Cyton comes from the existing OpenBCI LSL stream
python scripts/record_session.py --label pilot01

# Also save a copy of the Neon scene with the red circle burned in
python scripts/record_session.py --view --record-gaze-overlay

# Test the entire recording/preview pipeline without connecting any hardware
python scripts/record_session.py --simulate --view --duration 15 --label demo

# Only record existing LSL streams
python scripts/record_session.py --no-gopro --no-neon
```

Use `--no-gopro` or `--no-neon` to disable a device family. Use
`--no-external-lsl` for only streams created by this program, or repeat
`--lsl-name` to filter external streams by name. Omit this filter to include all
Cyton/OpenBCI outputs. Stream
names/types/channel metadata are retained in the XDF. Numeric acquisition rates
remain independent of the preview refresh rate. The selected stream's plot shows
every channel, centered and vertically offset for display; recordings retain original values.

The live viewer targets 30 updates per second, showing the latest available
camera frames. It caches the layout, copies only the selected signal and gaze
histories, and limits plotted EEG vertices while retaining peaks and missing-data
gaps. Camera previews are scaled once by OpenCV and copied straight into the
window buffer; unchanged titles reuse their rendered pixels; and each refresh
sends only the changing areas to the window (with TkAgg on Windows, every sent
pixel is copied into Tk). Slow rendering does not build a queue of old preview
frames and always leaves time for buttons and acquisition threads. Display buffers
use a separate lock from recording writes. Native backends without blitting use
a full-draw fallback. Actual refresh rate depends on the computer and backend.
The dependency file requires Matplotlib 3.7 or newer for the viewer controls.

To measure the viewer without connecting devices, run
`python scripts/benchmark_viewer.py --backend Agg --seconds 6`.
On macOS, use `--backend MacOSX` to include the native window and event loop;
on Windows, use `--backend TkAgg`. The benchmark supplies five camera previews,
twelve eight-channel numeric streams at 250 Hz, and 200 Hz gaze.
`blit_megapixels_per_update` is the area sent to the window per refresh.

## Raspberry Pi camera nodes

`--gopro-nodes [CONFIG]` (used by **Start Recording (Camera Nodes).bat**) replaces
USB GoPro discovery with the Raspberry Pi nodes listed in `gopro_nodes.json`.
Each node records its GoPro locally for the whole session; the laptop shows the
forwarded preview, records the nodes' LSL frame clocks and its own HTTP clock
pings (`GoPro_<n>_NodeClock`), and stops the nodes on Stop. **GoPros: START ALL /
STOP ALL** still add their markers and clip intervals, but node cameras record
continuously. Automatic exports wait until `ingest_nodes.py` (**Collect Camera
Videos.bat**) has collected the videos; it then runs calibration, the synced XDF
and the combined video. In the synced XDF, node frame clocks are added as new
`GoPro_<n>_<node>_Frames` streams, because their timing was assigned after
recording; every original chunk is still copied unchanged. Setup and timing
details: [PI_NODE_SETUP.md](PI_NODE_SETUP.md).

## Neon phone recording, synced after the session

The patient can carry the Neon glasses and the Companion phone on Wi-Fi. The live
scene and gaze stream to the laptop as before, but a busy or moving Wi-Fi link
can drop samples there; the Companion's own recording is complete. While Neon
is connected, the recorder checks the phone-to-PC clock offset every 60 s
(`--neon-offset-interval`) with Pupil Labs' time-echo protocol and saves it as
`Neon_ClockOffset`. After the session, export the recording (Pupil Cloud
"Timeseries Data + Scene Video", a Neon Player export, or the native folder
copied off the phone from `Documents/Neon Export`) and run:

```powershell
python scripts/neon_sync.py recordings/SESSION_FOLDER "D:/neon/2026-10-15_10-00-00-1a2b3c4d"
python scripts/neon_sync.py --latest "D:/neon/..."      # newest session
```

or drag the Neon folder onto **Sync Neon Recording.bat**. Outputs go to
`neon_companion/` in the session (numbered if it already exists): every CSV with
an added `... [lsl s]` column after each `... [ns]` timestamp, `.lsl.csv` tables
for native `.time` files, `Neon_Companion_Scene.frames.csv` for the scene video,
and `neon_sync.json`. Phone times are mapped with the drift trend plus a running
median of the offset checks, so hours of phone clock drift are followed. Sessions
recorded before this feature fall back to the minimum delay of the live gaze
stream, which includes the smallest Wi-Fi delay (a few ms). Two independent
checks are reported: live gaze must not appear to arrive before the phone
measured it, and events sent to the phone should land slightly after their XDF
markers (the phone stamps events on receipt). Original files are never changed.

`--register-scene` also copies the phone's scene video into `raw/` as
`Neon_Companion_Scene.mp4` after confirming its frame count matches the
timestamps, so calibration and the combined video can use it. Run it **before**
calibration, i.e. before **Collect Camera Videos.bat** in node mode, because an
existing `sync_calibration.json` is never replaced automatically. Pupil Cloud
scene videos begin with gray filler frames before the scene camera started;
they keep their own timestamps.

The phone runs about 4 hours at 200 Hz on battery. For longer sessions, power it
during recording through a USB-C hub with power delivery (see Pupil Labs' "Using
a USB hub" page) and a small power bank in the pouch.

## Saved files and timing

Each run creates a unique timestamped folder under `recordings/`. Source files
are in `raw/`; combined exports, synced XDF exports and `sync_diagnostics/` stay
at the top level. Pass the timestamped folder to calibration/export commands.

| File | Contents |
| --- | --- |
| `raw/streams.xdf` | Gaze, EEG, GoPro status/frame clocks, Neon frame clock, markers, external LSL |
| `raw/GoPro_<slot>_<recording-title>.mp4` | Received GoPro webcam videos for each Start/Stop interval |
| `raw/GoPro_<slot>_<recording-title>_aligned.mp4` | Optional equal-duration playback copies |
| `raw/Neon_Scene.mp4` | Received Neon scene video, without gaze burned into the image |
| `raw/Neon_Scene_Gaze.mp4` | Optional annotated copy, enabled by `--record-gaze-overlay` |
| `raw/*.frames.csv` | Zero-based encoded frame index, LSL timestamp, source Unix timestamp if available |
| `combined*.mp4`, `combined*.frames.csv` | Combined video and frame/sample mapping |
| `sync_streams*.xdf`, `sync_streams*.json` | Video-synced XDF and export report |
| `sync_diagnostics/` | Flash traces, diagnostic images and `sync_calibration.json` |
| `raw/session.json` | Settings, camera identities, Companion recording ID, timing policy, counts and errors |

The original-video `.frames.csv` columns are `frame_index`, `lsl_timestamp`, and
`source_unix_seconds`. The second column is the PC/LSL alignment clock. The third
is an optional timestamp supplied by the source (available for Neon, unavailable
for GoPro webcam frames). New CSVs leave unavailable values **blank**; older CSVs
contain `nan` (Not a Number) as a missing-value marker. That is not a failed frame
or an error in the second-column LSL timestamp. Numeric XDF streams continue using
NaN for this optional channel because a numeric channel cannot contain a blank.

GoPros use webcam mode: **video is saved on the PC, not on the cameras' SD
cards**. The Companion's original recording remains on the phone/its normal
Pupil storage; this script does not download it. PC recordings capture frames
and gaze delivered by the real-time API, which may omit samples under load;
the Companion recording is the source for full device data. Audio and Neon eye
camera videos are not captured by this script.

Video clocks and CSV indices correspond to the locally encoded frames. MP4s
use a constant playback rate (`--gopro-fps` and `--neon-fps`, default 30), so use
the saved timestamps for alignment, especially when frames are delayed or lost.
GoPro timestamps mark PC frame receipt, not exposure. Neon gaze/scene timestamps
also mark PC receipt; their original phone timestamps are saved in a separate
channel/CSV column. The red circle matches the closest received gaze sample to
the scene using these original phone timestamps, within 100 ms. It scales from
the original scene dimensions to the preview, and hides for stale, non-finite,
out-of-frame or not-worn gaze. The optional annotated MP4 uses gaze received when
the frame is saved; late gaze may therefore appear in preview but not in that
saved frame. Original scene video and gaze remain available for offline matching.
The separate gaze preview shows the last two seconds in scene pixel coordinates.

These arrival clocks provide approximate cross-device alignment and include
network/decode latency; they are not a claim of exposure-level synchronization.
BrainFlow PC timestamps map to LSL using a periodically refreshed wall-to-LSL
clock offset (every 10 s) so Windows wall-clock slewing does not drift EEG
timestamps; on Windows, setting the OpenBCI FTDI USB-serial driver Latency Timer
from its 16 ms default down to 1 ms reduces serial batching jitter. External LSL
timestamps stay unchanged, with measured LSL clock offsets stored separately in
standard XDF sender-clock format. A display-only adjustment handles external
streams using a foreign epoch; it does not repair such timestamps in the saved XDF.

An unavailable/stalled device is reported while the other devices continue.
Check console messages, preview frame ages and `raw/session.json` for missing data.
Worker failures produce a nonzero exit status. Stop normally and wait for
"Saved session" and check for errors; force-killing the process
can leave unfinished videos. Each encoder runs in its device worker; if the PC
cannot encode all cameras fast enough, lower camera resolution or use a faster
PC. Preview images alone are resized; saved frames retain received resolution.
On a normal stop, external LSL inlets drain the samples already queued when each
consumer observes the stop request. Samples still in transit are outside this
shutdown snapshot. Calibration and export reject CSVs with missing, reordered,
or duplicate frame indices, mismatched recorded counts, or invalid frame times.

`finished` in the manifest means acquisition ended. `xdf_finalized: false` means
XDF footer/flush completion failed; the error is retained and automatic exports
are skipped. Repeated shutdown calls can retry a failed manifest save without
duplicating stop markers or exports. Long shutdowns print which worker still
owns recording resources; a native call that never returns still requires device
or driver investigation.

Exports, calibration edits, and session organization share an OS lock per session.
A conflicting command exits with "Session is busy"; retry after the active command
finishes. The small `.session.lock` file remains in place, but its lock is released
on normal exit or process termination. Combined MP4, CSV, and manifest changes are
staged together, with rollback on reported publication errors. This does not make
multi-file publication immune to a power loss.

GoPro decoding starts immediately after the webcam command to reduce lost startup
headers. H.264 messages such as `non-existing PPS`, `decode_slice_header error`,
and `no frame!` can occur while the decoder waits for headers/a keyframe, or when
packets are lost. They do not by themselves mean the whole recording failed.
Check that preview frame ages stay low and that MP4/frame counts increase. If
decodable video stops, the worker reports its stall rather than silently claiming
to record. Idle marker/event streams say `Listening (no recent events)`; events
need not arrive continuously.

API references: [Pupil Labs simple API](https://pupil-labs.github.io/pl-realtime-api/v1.6.0/api/simple/)
and [BrainFlow board API](https://brainflow.readthedocs.io/en/stable/UserAPI.html).

## Verification

```powershell
python -m unittest discover -s scripts/tests -t scripts -v
```

Tests exercise synthetic acquisition, XDF readback, frame/CSV/XDF correspondence,
late external streams, and video-writer failure. Hardware/network operation still
needs a session with the actual cameras, glasses and board.
