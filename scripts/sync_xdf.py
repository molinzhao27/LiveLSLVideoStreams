"""Export video-calibrated sync_streams.xdf from a completed recording session.

python scripts/sync_xdf.py recordings/SESSION_FOLDER

Only video-frame timestamps and their metadata change. Other XDF chunks are
copied byte for byte, including EEG, gaze, events, and LSL clock offsets.
MP4 images remain in their separate files; XDF contains their frame clocks.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import struct
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from session_layout import calibration_path, manifest_path, raw_file, session_root
from session_lock import locked_session

import numpy as np

from video_sync import corrected_timestamps, read_frame_times
from xdf_writer import XDF_MAGIC, NUMPY_DTYPES, _varlen


def chunks(path):
    """Yield tag, content and exact original bytes; reject truncated input."""
    with Path(path).open("rb") as file:
        if file.read(4) != XDF_MAGIC:
            raise ValueError("Source is not an uncompressed XDF file")
        size = Path(path).stat().st_size
        while width := file.read(1):
            if width[0] not in (1, 4, 8):
                raise ValueError("Invalid XDF chunk length encoding")
            length_bytes = file.read(width[0])
            if len(length_bytes) != width[0]:
                raise ValueError("Truncated XDF chunk length")
            length = int.from_bytes(length_bytes, "little")
            if length < 2 or length > size-file.tell():
                raise ValueError("Truncated or invalid XDF chunk")
            payload = file.read(length)
            yield struct.unpack_from("<H", payload)[0], payload[2:], width+length_bytes+payload


def _stamp_map(raw, corrected, stamps):
    return stamps + np.interp(stamps, raw, corrected-raw)


def _plans(root, manifest, headers):
    plans = {}
    camera_clips = {}

    def register(name, raw, corrected, reports, clip=False):
        matches = [sid for sid, header in headers.items() if header.findtext("name") == name]
        if len(matches) != 1:
            raise ValueError(f"Expected one XDF stream named {name}; found {len(matches)}")
        sid = matches[0]
        header = headers[sid]
        if header.findtext("type") != "VideoFrameClock" or float(header.findtext("nominal_srate")) != 0:
            raise ValueError(f"{name}: expected an irregular video-frame clock")
        if (not len(raw) or not np.isfinite(raw).all() or not np.isfinite(corrected).all()
                or np.any(np.diff(raw) <= 0) or np.any(np.diff(corrected) <= 0)):
            raise ValueError(f"{name}: original/corrected frame times must increase and be finite")
        plans[sid] = {"name": name, "raw": raw, "corrected": corrected, "clip": clip,
                      "reports": reports, "count": 0, "first": None, "last": None,
                      "outside": 0, "footer": False, "last_raw": None}

    appended = []
    for video in manifest.get("videos", []):
        if not video.get("frames", 0):
            continue
        raw, rows = read_frame_times(raw_file(root, video["frame_times"]), video["frames"])
        corrected, report = corrected_timestamps(root, video["file"], raw)
        if report["mode"] not in ("measured_flash_correction", "clock_synced_only"):
            raise ValueError(f"Missing video calibration: {video['file']}; run calibrate_sync.py first")
        if video.get("frame_clock_in_xdf") is False:
            # Timed after recording (camera node or phone recording): add its frame clock.
            appended.append({"name": video["name"] + "_Frames", "raw": raw, "corrected": corrected,
                             "reports": [report], "video": video, "rows": rows})
            continue
        register(video["name"] + "_Frames", raw, corrected, [report], clip=True)
        if video.get("camera_slot"):
            camera_clips.setdefault(video["camera_slot"], []).append((raw, corrected, report))
    for slot, clips in camera_clips.items():
        clips.sort(key=lambda c: c[0][0])
        register(slot + "_StreamFrames", np.concatenate([c[0] for c in clips]),
                 np.concatenate([c[1] for c in clips]), [c[2] for c in clips])
    if not plans and not appended:
        raise ValueError("No recorded video streams to synchronize")
    return plans, appended


def _appended_chunks(sid, stream, report):
    """Header, zero clock offset, samples and footer for a frame clock timed after recording."""
    video = stream["video"]
    pts = [row.get("camera_pts_seconds") or "nan" for row in stream["rows"]]
    info = ET.Element("info")
    for key, value in (("name", stream["name"]), ("type", "VideoFrameClock"), ("channel_count", "3"),
                       ("nominal_srate", "0"), ("channel_format", "double64"),
                       ("source_id", f"sync-export-{video['file']}"), ("created_at", "0")):
        ET.SubElement(info, key).text = value
    desc = ET.SubElement(info, "desc")
    ET.SubElement(desc, "timestamp_policy").text = "Flash-corrected PC LSL clock; frame times assigned after recording"
    node = ET.SubElement(desc, "video_sync_export")
    ET.SubElement(node, "source_file").text = report["source"]
    ET.SubElement(node, "video_file").text = video["file"]
    ET.SubElement(node, "frame_times_file").text = video["frame_times"]
    ET.SubElement(node, "calibration_json").text = json.dumps(stream["reports"])
    ET.SubElement(node, "timing_json").text = json.dumps(video.get("timing", {}))
    channels = ET.SubElement(desc, "channels")
    for label, unit in (("frame_index", "count"), ("camera_pts_seconds", "s"), ("uncorrected_lsl_timestamp", "s")):
        channel = ET.SubElement(channels, "channel")
        ET.SubElement(channel, "label").text = label
        ET.SubElement(channel, "unit").text = unit
    stamps = np.asarray(stream["corrected"], dtype="<f8")
    records = np.empty(len(stamps), dtype=[("flag", "u1"), ("ts", "<f8"), ("values", "<f8", (3,))])
    records["flag"], records["ts"] = 8, stamps
    records["values"] = np.column_stack([np.arange(len(stamps)), np.asarray(pts, dtype=float), stream["raw"]])
    footer = ET.Element("info")
    for key, value in (("first_timestamp", float(stamps[0])), ("last_timestamp", float(stamps[-1])),
                       ("sample_count", len(stamps)),
                       ("measured_srate", float(len(stamps)/(stamps[-1]-stamps[0])) if len(stamps) > 1 else 0.)):
        ET.SubElement(footer, key).text = repr(value)
    yield 2, _xml_content(sid, info)
    yield 4, struct.pack("<Idd", sid, float(stamps[0]), 0.)
    for start in range(0, len(records), 100000):
        block = records[start:start+100000]
        yield 3, struct.pack("<I", sid) + _varlen(len(block)) + block.tobytes()
    yield 6, _xml_content(sid, footer)


def _rewrite_samples(content, plan, header):
    # record_session writes explicit timestamps for every sample. Reject other
    # encodings rather than reinterpret a source produced by another recorder.
    if len(content) < 6:
        raise ValueError("Truncated video sample chunk")
    width = content[4]
    if width not in (1, 4, 8) or len(content) < 5+width:
        raise ValueError("Invalid sample count encoding")
    count = int.from_bytes(content[5:5+width], "little")
    fmt = header.findtext("channel_format")
    channels = int(header.findtext("channel_count"))
    if fmt not in NUMPY_DTYPES or channels < 1:
        raise ValueError("Unsupported video-frame channel format")
    dtype = np.dtype([("flag", "u1"), ("ts", "<f8"), ("values", NUMPY_DTYPES[fmt], (channels,))])
    if len(content) != 5+width+count*dtype.itemsize:
        raise ValueError("Video sample layout differs from record_session's explicit timestamps")
    data = np.frombuffer(content, dtype=dtype, offset=5+width, count=count).copy()
    if not np.all(data["flag"] == 8):
        raise ValueError("Video sample timestamps must be explicit")
    if not count:
        return content
    raw = data["ts"].copy()
    if not np.isfinite(raw).all() or np.any(np.diff(raw) <= 0) or (plan["last_raw"] is not None and raw[0] <= plan["last_raw"]):
        raise ValueError(f"{plan['name']}: non-increasing source timestamps")
    if plan["clip"]:
        first = plan["count"]
        last = first+count
        if (last > len(plan["raw"]) or not np.array_equal(data["values"][:, 0], np.arange(first, last))
                or not np.allclose(raw, plan["raw"][first:last], rtol=0, atol=1e-8)):
            raise ValueError(f"{plan['name']}: XDF frame samples do not match the video CSV")
        corrected = plan["corrected"][first:last]
    else:
        corrected = _stamp_map(plan["raw"], plan["corrected"], raw)
        plan["outside"] += int(np.sum((raw < plan["raw"][0]) | (raw > plan["raw"][-1])))
    if np.any(np.diff(corrected) <= 0) or (plan["last"] is not None and corrected[0] <= plan["last"]):
        raise ValueError(f"{plan['name']}: calibration would reverse frame order")
    data["ts"] = corrected
    if plan["first"] is None:
        plan["first"] = float(corrected[0])
    plan["last"] = float(corrected[-1])
    plan["last_raw"] = float(raw[-1])
    plan["count"] += count
    return content[:5+width]+data.tobytes()


def _xml_content(sid, element):
    return struct.pack("<I", sid)+ET.tostring(element, encoding="utf-8", xml_declaration=True)


@locked_session
def export_synced_xdf(folder):
    root = session_root(folder).resolve()
    manifest = json.loads(manifest_path(root).read_text(encoding="utf-8"))
    if not manifest.get("finished"):
        raise ValueError("Stop recording before exporting")
    if manifest.get("xdf_finalized") is False:
        raise ValueError("Source XDF finalization failed; inspect the session errors before exporting")
    source = raw_file(root, "streams.xdf")
    headers = {}
    for tag, content, _ in chunks(source):
        if tag == 2:
            sid = struct.unpack_from("<I", content)[0]
            if sid in headers:
                raise ValueError("Duplicate XDF stream ID")
            headers[sid] = ET.fromstring(content[4:])
    plans, appended = _plans(root, manifest, headers)
    with source.open("rb") as file:
        source_hash = hashlib.file_digest(file, "sha256").hexdigest()
    report = {"source": source.relative_to(root).as_posix(), "source_sha256": source_hash,
              "scope": "Video-frame streams only; all other chunks preserved byte for byte",
              "calibration": json.loads((calibration_path(root)).read_text(encoding="utf-8")),
              "limitation": "Flash calibration validates its recorded burst only; later transport latency changes are unmeasured",
              "preview_policy": "Interpolate clip corrections between recorded intervals; hold nearest offset outside them",
              "streams": [], "unchanged_streams": [{"id": sid, "name": h.findtext("name")} for sid, h in headers.items() if sid not in plans]}
    output = root/"sync_streams.xdf"
    index = 1
    while output.exists() or output.with_suffix(".json").exists():
        index += 1
        output = root/f"sync_streams_{index}.xdf"
    with tempfile.NamedTemporaryFile(dir=root, prefix=".sync_xdf_", suffix=".tmp", delete=False) as file:
        temporary = Path(file.name)
    temporary_report = temporary.with_suffix(".json")
    report_path = output.with_suffix(".json")
    try:
        with temporary.open("wb") as file:
            file.write(XDF_MAGIC)
            for tag, content, original in chunks(source):
                sid = struct.unpack_from("<I", content)[0] if tag in (2, 3, 4, 6) else None
                if sid not in plans:
                    file.write(original)
                    continue
                plan = plans[sid]
                if tag == 2:
                    header = headers[sid]
                    desc = header.find("desc")
                    if desc is None:
                        desc = ET.SubElement(header, "desc")
                    node = ET.SubElement(desc, "video_sync_export")
                    ET.SubElement(node, "source_file").text = report["source"]
                    ET.SubElement(node, "source_sha256").text = report["source_sha256"]
                    policy = desc.find("timestamp_policy")
                    if policy is None:
                        policy = ET.SubElement(desc, "timestamp_policy")
                    ET.SubElement(node, "original_timestamp_policy").text = policy.text or "Unspecified"
                    policy.text = "Flash-corrected PC LSL clock; original frame indices and source Unix channels retained"
                    ET.SubElement(node, "calibration_json").text = json.dumps(plan["reports"])
                    ET.SubElement(node, "scope").text = report["limitation"]
                    content = _xml_content(sid, header)
                elif tag == 3:
                    if plan["footer"]:
                        raise ValueError("Video samples occur after stream footer")
                    content = _rewrite_samples(content, plan, headers[sid])
                elif tag == 4:
                    if len(content) != 20 or struct.unpack_from("<d", content, 12)[0] != 0:
                        raise ValueError(f"{plan['name']}: expected local PC clock with zero clock offset")
                    file.write(original)
                    continue
                elif tag == 6:
                    if plan["footer"]:
                        raise ValueError("Duplicate video stream footer")
                    footer = ET.fromstring(content[4:])
                    count = plan["count"]
                    if int(footer.findtext("sample_count", "-1")) != count:
                        raise ValueError(f"{plan['name']}: incomplete source XDF sample count")
                    first, last = plan["first"], plan["last"]
                    values = {"first_timestamp": first or 0., "last_timestamp": last or 0.,
                              "measured_srate": count/(last-first) if count > 1 else 0.}
                    for key, value in values.items():
                        node = footer.find(key)
                        if node is None:
                            node = ET.SubElement(footer, key)
                        node.text = repr(value)
                    content = _xml_content(sid, footer)
                    plan["footer"] = True
                payload = struct.pack("<H", tag)+content
                file.write(_varlen(len(payload))+payload)
            next_id = max(headers, default=0) + 1
            for stream in appended:
                for tag, content in _appended_chunks(next_id, stream, report):
                    payload = struct.pack("<H", tag) + content
                    file.write(_varlen(len(payload)) + payload)
                report["streams"].append({"id": next_id, "name": stream["name"], "samples": len(stream["corrected"]),
                                          "added": "frame clock timed after recording",
                                          "video_calibrations": stream["reports"]})
                next_id += 1
        for sid, plan in plans.items():
            if not plan["footer"] or (plan["clip"] and plan["count"] != len(plan["raw"])):
                raise ValueError(f"{plan['name']}: missing frames or incomplete XDF footer")
            report["streams"].append({"id": sid, "name": plan["name"], "samples": plan["count"],
                "video_calibrations": plan["reports"], "preview_frames_outside_recorded_clips": plan["outside"]})
        # Prepare both files before publishing either; a failed report must not
        # leave an XDF that looks like a completed export.
        report["file"] = output.name
        temporary_report.write_text(json.dumps(report, indent=2), encoding="utf-8")
        temporary_report.rename(report_path)
        try:
            temporary.rename(output)
        except BaseException:
            report_path.unlink()
            raise
    finally:
        temporary.unlink(missing_ok=True)
        temporary_report.unlink(missing_ok=True)
    print(f"Saved {output}: corrected {len(plans)} video-frame streams; added {len(appended)}; "
          f"retained {len(headers)-len(plans)} other streams unchanged")
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("session", type=Path)
    args = parser.parse_args()
    try:
        export_synced_xdf(args.session)
    except (ValueError, OSError, ET.ParseError, struct.error) as exc:
        parser.exit(1, f"Video XDF export failed: {exc}\n")


if __name__ == "__main__":
    main()
