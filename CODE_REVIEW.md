# Recording robustness review

Reviewed `main` at `f24ba5fb8e1dc7b32e681711c7b85dcbf5b440ad` on
2026-09-21. Fixes are local on `fix/recording-robustness-review`.
The review covered the Python scripts, existing tests, launchers, and recording
documentation, concentrating on data loss, frame correspondence, shutdown,
export recovery, and misleading success or accuracy reports.

The original 59 tests passed. Added failure cases exposed defects that the
original suite did not cover. The completed suite has **97 passing tests**,
including **38 new regression tests**. No new dependencies or acquisition
features were added.

| Priority | Finding and trigger | Fix and evidence |
| --- | --- | --- |
| P1 | **Buffered LSL samples were dropped at shutdown.** `external_lsl_worker` exited after one pull when Stop was requested, even with more samples queued. | Snapshot the inlet backlog and drain it with nonblocking reads before closing. The regression previously retained 1 of 5,001 samples; it now retains all 5,001, and terminates even if the sender continues publishing. |
| P1 | **A cleanup failure could leave an owned Neon recording running.** A CSV/encoder close error skipped the remaining sinks, Companion stop/save, and device close. An outlet/sink setup failure could also leak the already connected device. GoPro decoder cleanup had the same short-circuit problem. | Every acquired resource has a cleanup path; all cleanup actions are attempted even when another fails. Tests inject setup, CSV, encoder, and decoder release failures and verify that device stop/save and close still run. |
| P1 | **Damaged frame CSVs could silently mislabel video frames.** The compositor used CSV row position as the decoded-frame index without checking saved indices or manifest counts. Calibration and alignment made similar assumptions. | One shared reader checks consecutive indices starting at zero, recorded counts when available, and finite, strictly increasing timestamps. Calibration, compositing, alignment, XDF export, and the gaze panel use it. Missing rows, reordered indices, and duplicate timestamps are rejected before exporting. |
| P1 | **An aligned-video retry overwrote the previous export.** `align_gopro_video` opened a fixed output filename directly and could leave a partial MP4/CSV after decoding failed. | Number repeated exports, encode in a temporary directory, and publish finalized files. Tests verify byte preservation of previous exports and removal of failed attempts. |
| P1 | **Opening an existing XDF path destroyed its contents.** `XdfWriter` used truncating write mode; the standalone recorder generated names with only second precision. | Create XDF files exclusively and use microseconds in standalone recording names. A regression verifies that an existing recording stays byte-for-byte intact. The XDF self-test uses a unique temporary filename. |
| P1 | **The standalone GoPro utility could claim recorded frames with no usable MP4.** It never checked whether the video writer opened, published the frame clock before writing, and left decoder exceptions outside its error reporting. | Check the encoder, write before publishing the frame clock, reject resolution changes, and record worker errors. Tests verify that a failed encoder publishes no recorded frame and that decoder failures are reported with resources released. |
| P1 | **Standalone GoPro shutdown could abandon MP4 finalization.** Webcam workers were daemon threads and the main program waited only five seconds before returning success. | Webcam workers are non-daemon, capture open/read calls have explicit timeouts, shutdown joins workers through cleanup, and worker failures produce a nonzero exit. A regression checks finalization and the exit status. |
| P2 | **A failed export report left an apparently complete synchronized XDF.** `sync_xdf` published its XDF before writing the JSON report. | Stage the report before publication, clean temporary files, and remove a published report if publishing the XDF fails. A disk-full regression leaves no export and a retry reuses the original name. |
| P2 | **Manual calibration changes retained obsolete accuracy claims.** Appending an anchor kept the automatic constant-offset model and the old held-out-flash/cross-camera validation. Contradictory anchors could poison the calibration file. | Manual edits select the documented piecewise model, invalidate affected accuracy claims, and validate anchor ordering before replacing the file. Tests verify the changed mapping and preservation of the old file when a new match is invalid. |
| P2 | **Repeated decode failures could evade the GoPro stall check.** A successful packet/frame grab followed by failed retrieval did not check the time since the last decoded frame. | Check both failure paths against the last successful decode and pause between failed attempts. Tests reproduce the retrieval-only stall. The standalone utility now also binds its decoder immediately instead of consuming startup headers in a UDP probe first. |
| P2 | **GoPro status storage errors were treated as network hiccups.** The camera poll caught exceptions from XDF/LSL publication as though they came from the HTTP request. | Keep publication outside the recoverable network-error handler. A disk-full regression verifies propagation to the worker error handler. |
| P1 | **Shutdown was not safely repeatable.** Repeated close calls wrote to a closed XDF; an initial idempotence guard then prevented retrying a failed manifest save. Startup/header failures could leak the new file. | Separate source finalization, export attempts, and final manifest persistence. Regression tests retry failures before and after exports, verify exactly one stop marker, and verify file closure after startup failures. XDF footer errors set `xdf_finalized: false`, remain in the error list, and suppress automatic exports. |
| P1 | **Concurrent export processes could overwrite each other's files or manifest changes.** Filename checks and renames were uncoordinated, especially on POSIX where rename replaces an existing destination. | Shared per-session OS locks guard exports, calibration edits, and organization, with same-thread nesting for automatic workflows. Tests cover conflicting threads and real processes, raw/root path aliases, exception/process cleanup, and preservation of the lock inode during organization. |
| P2 | **Composite publication and cleanup were incomplete on failure.** Manifest write errors left an unregistered MP4/CSV; an encoder release error skipped decoder cleanup. | Stage the updated manifest with both media files and roll back reported publication failures. Attempt every decoder close even if encoder finalization fails. Tests preserve previous exports byte-for-byte and successfully retry after write/replace failures. |
| P2 | **Viewer work scaled with hidden streams and repeated redraws.** Every refresh copied all histories, held the XDF lock, rebuilt axes, and added a fixed sleep after rendering. GoPro previews were resized twice during recording. | Separate preview locking, copy only displayed histories, reuse artists/backgrounds, bound trace vertices, and schedule refreshes against elapsed time. GoPro frames are resized once; unused overlay previews are omitted. Recording/XDF paths retain all their samples and source frames. |
| P2 | **Display edge cases were misleading or fragile.** Changed camera aspect ratios retained the old image extent; failed cameras could keep an apparently normal last image; invalid data could trigger plotting warnings; closing a flash during GUI event dispatch could record a phase that never completed. | Update image extents with geometry, retain frame-age/error messages, handle invalid/stale samples, and guard flash phase publication after event dispatch. Tests cover stream switching, cached/full-draw paths, resize, image saving at another DPI, and cancelled flash markers. |

The changes use the existing architecture: shared CSV validation, explicit
resource cleanup, and temporary files for export recovery. Two unused local
variables were removed, and `SESSION_README.md` documents shutdown draining,
export retry behavior, and manual calibration invalidation.

## Verification

Test environment: macOS, Python 3.13.5 in the repository's `.venv`, dependencies
installed from `requirements-session.txt`; Apple M5 Pro, 48 GiB RAM,
Matplotlib 3.11.2, NumPy 2.5.3, OpenCV 5.0.0.

```sh
.venv/bin/python -m unittest discover -s scripts/tests -t scripts -v
uvx ruff check scripts --select F,E9
.venv/bin/python -m compileall -q scripts
git diff --check
```

All 97 tests pass. Static checks, byte compilation, and whitespace checks pass.
The suite includes real local LSL streams, actual MP4 encoding/decoding, XDF
readback, synthetic flash calibration, and preservation of non-video XDF chunks.

The additional command-line smoke test was:

```sh
LSLAPICFG=scripts/tests/lsl_api.cfg .venv/bin/python scripts/record_session.py \
  --simulate --duration 2 --record-gaze-overlay --sync-gopro-videos \
  --label code-review --out-dir recordings/review-smoke
```

It completed with no session errors. Independent readback verified six source
videos against their CSV and XDF frame clocks, four aligned copies with 62 frames
each, a 63-frame combined video, 14 XDF streams, and the EEG/accelerometer/gaze
panel. The generated session is under `recordings/review-smoke/` and is ignored
by Git.

The follow-up native-window smoke test used `MPLBACKEND=MacOSX`, `--simulate
--view --duration 3 --record-gaze-overlay --sync-gopro-videos`. Independent
readback verified all six original MP4s against CSV and XDF frame clocks (37
frames per GoPro and 38 per Neon video), four 87-frame aligned copies, an
87-frame combined video, and 14 finalized XDF streams. The combined panel
contained EEG, accelerometer, and gaze with no warnings. Session errors were
empty. Outputs and `verification.json` are under `recordings/viewer-review-smoke/`.

## Live viewer measurements

The repeatable benchmark supplies five 640x360 camera previews at about 30 Hz,
twelve numeric streams with eight channels at 250 Hz, and ten seconds of history.
Each run lasts six seconds and excludes the first two updates for warmup. It
measures the actual viewer loop with synthetic inputs, not hardware transport
latency. Source acquisition and MP4 encoding are separately covered by the native
recording smoke test above.

| Backend | Before: updates/s | After: updates/s | Before: p95 update interval | After: p95 update interval |
| --- | ---: | ---: | ---: | ---: |
| Agg, synchronous rendering | 5.49 | 10.98 | 186.0 ms | 94.7 ms |
| MacOSX, native window | 11.75 | 12.44 | 86.1 ms | 80.9 ms |

Agg median render/update work fell from 65.8 ms to 35.0 ms. Native work timings
are not directly comparable because the old loop deferred drawing into its event
loop; the table compares full update intervals instead. The native displayed
buffer was also inspected for layout, trace, image, gaze, and status rendering.

```sh
LSLAPICFG=scripts/tests/lsl_api.cfg .venv/bin/python scripts/benchmark_viewer.py \
  --backend Agg --seconds 6 --output recordings/viewer-after-agg.json
LSLAPICFG=scripts/tests/lsl_api.cfg .venv/bin/python scripts/benchmark_viewer.py \
  --backend MacOSX --seconds 6 --snapshot recordings/viewer-native-buffer.png \
  --output recordings/viewer-final-native.json
```

The baseline used the viewer at commit `40aa7cb`. Measurements are local results,
not a guaranteed refresh rate on other machines. JSON results and the rendered
buffer image are ignored recording artifacts; the benchmark itself is tracked.

## Limits

Actual GoPros, Neon glasses/Companion, Cyton hardware, and the Windows launchers
were not exercised. Device tests use mocks; a physical recording is still needed
to validate firmware behavior, USB/network interruptions, and display timing.
An encoder that silently fails after opening, or a native device call that never
returns, cannot be fully characterized with these tests.

Concurrent commands from this project now coordinate per session. External tools
that ignore the lock, network filesystems with different locking semantics, power
loss during multi-file publication, and the Windows lock branch were not tested.
