#!/usr/bin/env python3
"""Deterministic video QC CLI replacing ad-hoc ffmpeg inspections.

Subcommands:
  inspect      Run stream probe, EBU R128 loudness, first-frame luma check,
               hard-cut detection, and emit one timestamped contact sheet.
  zoom-frames  Extract 1-4 suspect timestamps (optional pixel crop) into one
               compact zoom contact sheet for Stage 2 inspection.
  slice-audio  Extract a surgical PCM WAV audio slice for spot checks.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
from typing import Any

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_VIOLATION = 2

_MAX_GRID_DIM = 8
_MAX_ZOOM_TIMESTAMPS = 4
_ENDCARD_OFFSET_SEC = 0.3
_DURATION_TOL_SEC = 0.05

_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\b(api[_-]?key|token|secret|password)\s*[:=]\s*['\"]?[^\s'\";,]{6,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:sk|ghp|gho|xoxb|xoxp|AKIA)[-_A-Za-z0-9]{12,}"),
)


class QcError(Exception):
    """Fail-closed operational or input validation error (exit code 1)."""


def redact_secrets(text: str) -> str:
    """Mask obvious tokens, keys, and credential pairs before output."""
    out = text
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub("[REDACTED]", out)
    return out


def _ensure_finite(value: float, label: str) -> float:
    if not math.isfinite(value):
        raise QcError(f"Invalid non-finite value for {label}.")
    return value


def validate_no_traversal(raw_path: str) -> str:
    """Reject empty strings, NUL bytes, and literal '..' traversal segments."""
    if not raw_path or "\x00" in raw_path:
        raise QcError("Path must be non-empty and contain no NUL bytes.")
    if ".." in Path(raw_path).parts:
        raise QcError(f"Path traversal segment '..' is not allowed: {raw_path}")
    return raw_path


def validate_input_file(raw_path: str) -> Path:
    """Validate that an input path exists, is a regular file, and is not a symlink."""
    cleaned = validate_no_traversal(raw_path)
    p = Path(cleaned)
    try:
        st = os.lstat(p)
    except OSError as exc:
        raise QcError(f"Cannot access input file '{cleaned}': {exc.strerror or exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise QcError(f"Symlink input is rejected: {cleaned}")
    if not stat.S_ISREG(st.st_mode):
        raise QcError(f"Input path must be a regular file: {cleaned}")
    return p


def validate_output_dir(raw_path: str) -> Path:
    """Validate an output directory path, rejecting symlinks and non-directories."""
    cleaned = validate_no_traversal(raw_path)
    p = Path(cleaned)
    if os.path.islink(p):
        raise QcError(f"Symlink output directory is rejected: {cleaned}")
    if p.exists() and not p.is_dir():
        raise QcError(f"Output directory path is not a directory: {cleaned}")
    if p.parent.exists() and os.path.islink(p.parent):
        raise QcError(f"Symlink parent directory is rejected: {p.parent}")
    p.mkdir(parents=True, exist_ok=True)
    return p


def validate_output_file(raw_path: str) -> Path:
    """Validate an output file path, rejecting symlinks and directories."""
    cleaned = validate_no_traversal(raw_path)
    p = Path(cleaned)
    if os.path.islink(p):
        raise QcError(f"Symlink output file is rejected: {cleaned}")
    if p.exists() and p.is_dir():
        raise QcError(f"Output file path is a directory: {cleaned}")
    if p.parent.exists() and os.path.islink(p.parent):
        raise QcError(f"Symlink parent directory is rejected: {p.parent}")
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def require_binary(name: str) -> str:
    """Ensure a required CLI binary exists on PATH."""
    found = shutil.which(name)
    if not found:
        raise QcError(f"Required binary '{name}' was not found on PATH.")
    return found


def _run_subprocess(cmd: list[str], label: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise QcError(f"Failed to execute {label}: {redact_secrets(str(exc))}") from exc


def parse_fps(raw: str) -> float:
    """Parse ffprobe rational fps string like '30000/1001' safely."""
    text = (raw or "").strip()
    if not text:
        return 0.0
    if "/" in text:
        num_s, den_s = text.split("/", 1)
        try:
            num = float(num_s)
            den = float(den_s)
        except ValueError:
            return 0.0
        if den == 0.0:
            return 0.0
        val = num / den
        return round(val, 4) if math.isfinite(val) and val >= 0.0 else 0.0
    try:
        val = float(text)
    except ValueError:
        return 0.0
    return round(val, 4) if math.isfinite(val) and val >= 0.0 else 0.0


def probe_streams(video_path: Path) -> dict[str, Any]:
    """Run ffprobe and extract normalized video/audio/container metadata."""
    ffprobe = require_binary("ffprobe")
    cmd = [
        ffprobe,
        "-v", "error",
        "-show_format",
        "-show_streams",
        "-print_format", "json",
        str(video_path),
    ]
    proc = _run_subprocess(cmd, "ffprobe")
    if proc.returncode != 0:
        detail = redact_secrets(proc.stderr.strip()[:300])
        raise QcError(f"ffprobe failed for '{video_path.name}': {detail}")
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise QcError(f"ffprobe returned invalid JSON: {exc}") from exc

    streams = payload.get("streams") or []
    fmt = payload.get("format") or {}
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if video_stream is None:
        raise QcError(f"No video stream found in '{video_path.name}'.")

    raw_dur = fmt.get("duration") or video_stream.get("duration") or "0"
    try:
        duration_sec = float(raw_dur)
    except (TypeError, ValueError) as exc:
        raise QcError(f"Invalid video duration reported by ffprobe: {raw_dur!r}") from exc
    if not math.isfinite(duration_sec) or duration_sec <= 0.0:
        raise QcError(f"Video duration must be positive, got {duration_sec}.")

    fps = parse_fps(str(video_stream.get("r_frame_rate") or ""))
    if fps == 0.0:
        fps = parse_fps(str(video_stream.get("avg_frame_rate") or ""))

    file_size = video_path.stat().st_size
    audio_sr = None
    audio_ch = None
    if audio_stream is not None:
        try:
            audio_sr = int(audio_stream["sample_rate"]) if audio_stream.get("sample_rate") else None
        except (TypeError, ValueError):
            audio_sr = None
        try:
            audio_ch = int(audio_stream["channels"]) if audio_stream.get("channels") is not None else None
        except (TypeError, ValueError):
            audio_ch = None

    return {
        "width": int(video_stream.get("width") or 0),
        "height": int(video_stream.get("height") or 0),
        "fps": fps,
        "duration_sec": round(duration_sec, 4),
        "video_codec": video_stream.get("codec_name"),
        "audio_codec": audio_stream.get("codec_name") if audio_stream else None,
        "audio_sample_rate": audio_sr,
        "audio_channels": audio_ch,
        "file_size_bytes": file_size,
        "has_video": True,
        "has_audio": audio_stream is not None,
    }


def _parse_db_value(raw: str) -> float:
    token = raw.strip().lower()
    if token in ("-inf", "inf", "nan"):
        return -70.0
    return round(float(token), 2)


def parse_ebur128_summary(stderr_text: str) -> dict[str, float | None]:
    """Parse integrated loudness (I), LRA, and true peak from ffmpeg ebur128 stderr."""
    summary_idx = stderr_text.rfind("Summary:")
    section = stderr_text[summary_idx:] if summary_idx != -1 else stderr_text

    i_match = re.search(r"Integrated loudness:\s+I:\s*([^\s]+)\s*LUFS", section)
    lra_match = re.search(r"Loudness range:\s+LRA:\s*([^\s]+)\s*LU", section)
    tp_match = re.search(r"True peak:\s+Peak:\s*([^\s]+)\s*dBFS", section)

    return {
        "integrated_lufs": _parse_db_value(i_match.group(1)) if i_match else None,
        "lra_lu": _parse_db_value(lra_match.group(1)) if lra_match else None,
        "true_peak_dbfs": _parse_db_value(tp_match.group(1)) if tp_match else None,
    }


def measure_loudness(video_path: Path) -> dict[str, float | None]:
    """Measure EBU R128 integrated loudness, LRA, and true peak."""
    ffmpeg = require_binary("ffmpeg")
    cmd = [
        ffmpeg,
        "-nostats", "-hide_banner", "-loglevel", "info",
        "-i", str(video_path),
        "-vn",
        "-af", "ebur128=peak=true",
        "-f", "null", "-",
    ]
    proc = _run_subprocess(cmd, "ffmpeg ebur128")
    if proc.returncode != 0:
        detail = redact_secrets(proc.stderr.strip()[-300:])
        raise QcError(f"ebur128 loudness check failed: {detail}")
    return parse_ebur128_summary(proc.stderr)


def parse_signalstats_yavg(text: str) -> float | None:
    """Extract mean luma (YAVG) from signalstats metadata output."""
    match = re.search(r"lavfi\.signalstats\.YAVG=([0-9]+(?:\.[0-9]+)?)", text)
    if not match:
        return None
    return round(float(match.group(1)), 2)


def measure_first_frame_luma(video_path: Path) -> float:
    """Measure mean luma (0-255) of the first frame at 0.0s."""
    ffmpeg = require_binary("ffmpeg")
    cmd = [
        ffmpeg,
        "-nostats", "-hide_banner", "-loglevel", "error",
        "-i", str(video_path),
        "-frames:v", "1",
        "-vf", "signalstats,metadata=print:file=-",
        "-f", "null", "-",
    ]
    proc = _run_subprocess(cmd, "ffmpeg signalstats")
    if proc.returncode != 0:
        detail = redact_secrets(proc.stderr.strip()[:300])
        raise QcError(f"First-frame luma check failed: {detail}")
    luma = parse_signalstats_yavg(proc.stdout + "\n" + proc.stderr)
    if luma is None:
        raise QcError("Could not parse first-frame YAVG from ffmpeg signalstats output.")
    return luma


def parse_scene_timestamps(stderr_text: str) -> list[float]:
    """Extract sorted, deduplicated scene-change timestamps from showinfo output."""
    times: list[float] = []
    for match in re.finditer(r"pts_time:([0-9]+(?:\.[0-9]+)?)", stderr_text):
        ts = round(float(match.group(1)), 3)
        if not times or abs(ts - times[-1]) > 0.02:
            times.append(ts)
    return sorted(times)


def detect_hard_cuts(video_path: Path, threshold: float) -> list[float]:
    """Detect abrupt scene-change timestamps using ffmpeg select scene score."""
    ffmpeg = require_binary("ffmpeg")
    cmd = [
        ffmpeg,
        "-nostats", "-hide_banner", "-loglevel", "info",
        "-i", str(video_path),
        "-an",
        "-vf", f"select='gt(scene,{threshold:.4f})',showinfo",
        "-f", "null", "-",
    ]
    proc = _run_subprocess(cmd, "ffmpeg scene-cut")
    if proc.returncode != 0:
        detail = redact_secrets(proc.stderr.strip()[-300:])
        raise QcError(f"Hard-cut detection failed: {detail}")
    return parse_scene_timestamps(proc.stderr)


def build_sample_timestamps(duration_sec: float, count: int) -> list[float]:
    """Return evenly spaced timestamps always including 0.0s and duration - 0.3s."""
    if count <= 1:
        return [0.0]
    end_ts = max(0.0, duration_sec - _ENDCARD_OFFSET_SEC)
    return [round((idx / (count - 1)) * end_ts, 3) for idx in range(count)]


def has_drawtext_filter() -> bool:
    """Check whether the installed ffmpeg build includes the drawtext filter."""
    ffmpeg = require_binary("ffmpeg")
    proc = _run_subprocess([ffmpeg, "-hide_banner", "-filters"], "ffmpeg -filters")
    if proc.returncode != 0:
        return False
    return bool(re.search(r"\bdrawtext\b", proc.stdout))


def _render_sheet_ffmpeg(
    *,
    video_path: Path,
    out_path: Path,
    timestamps: list[float],
    cols: int,
    rows: int,
    tile_width: int,
    crop: tuple[int, int, int, int] | None,
    use_drawtext: bool,
) -> subprocess.CompletedProcess[str]:
    ffmpeg = require_binary("ffmpeg")
    cmd: list[str] = [ffmpeg, "-y", "-nostats", "-hide_banner", "-loglevel", "error"]
    for ts in timestamps:
        cmd += ["-ss", f"{ts:.3f}", "-i", str(video_path)]

    filter_parts: list[str] = []
    labels: list[str] = []
    for idx, ts in enumerate(timestamps):
        chain: list[str] = []
        if crop is not None:
            cw, ch, cx, cy = crop
            chain.append(f"crop={cw}:{ch}:{cx}:{cy}")
        chain.append(f"scale={tile_width}:-2")
        if use_drawtext:
            label_text = f"{ts:.2f}s"
            chain.append(
                f"drawtext=text='{label_text}':x=8:y=8:fontsize=18:"
                "fontcolor=white:box=1:boxcolor=black@0.65:boxborderw=4"
            )
        chain.append("setsar=1")
        out_label = f"[v{idx}]"
        filter_parts.append(f"[{idx}:v]{','.join(chain)}{out_label}")
        labels.append(out_label)

    if len(timestamps) == 1:
        filter_complex = ";".join(filter_parts)
        map_label = labels[0]
    else:
        concat_node = f"{''.join(labels)}concat=n={len(timestamps)}:v=1:a=0,tile={cols}x{rows}[outv]"
        filter_parts.append(concat_node)
        filter_complex = ";".join(filter_parts)
        map_label = "[outv]"

    cmd += [
        "-filter_complex", filter_complex,
        "-map", map_label,
        "-frames:v", "1",
        "-q:v", "4",
        str(out_path),
    ]
    return _run_subprocess(cmd, "ffmpeg contact-sheet")


def build_contact_sheet(
    *,
    video_path: Path,
    out_path: Path,
    timestamps: list[float],
    cols: int,
    rows: int,
    tile_width: int,
    crop: tuple[int, int, int, int] | None = None,
) -> bool:
    """Build a single JPEG contact sheet; return True if timestamp text was drawn."""
    if os.path.islink(out_path):
        raise QcError(f"Symlink output file is rejected: {out_path}")

    try_overlay = has_drawtext_filter()
    if try_overlay:
        proc = _render_sheet_ffmpeg(
            video_path=video_path,
            out_path=out_path,
            timestamps=timestamps,
            cols=cols,
            rows=rows,
            tile_width=tile_width,
            crop=crop,
            use_drawtext=True,
        )
        if proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
            return True

    proc = _render_sheet_ffmpeg(
        video_path=video_path,
        out_path=out_path,
        timestamps=timestamps,
        cols=cols,
        rows=rows,
        tile_width=tile_width,
        crop=crop,
        use_drawtext=False,
    )
    if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        detail = redact_secrets(proc.stderr.strip()[:300])
        raise QcError(f"Contact sheet generation failed: {detail}")
    return False


def parse_timestamps_arg(raw: str) -> list[float]:
    """Parse 1-4 comma-separated non-negative finite timestamps."""
    parts = [p.strip() for p in (raw or "").split(",") if p.strip()]
    if not parts:
        raise QcError("At least one timestamp must be provided.")
    if len(parts) > _MAX_ZOOM_TIMESTAMPS:
        raise QcError(f"At most {_MAX_ZOOM_TIMESTAMPS} timestamps are allowed for zoom-frames.")
    values: list[float] = []
    for part in parts:
        try:
            val = float(part)
        except ValueError as exc:
            raise QcError(f"Invalid timestamp '{part}'.") from exc
        if not math.isfinite(val) or val < 0.0:
            raise QcError(f"Timestamp must be a finite value >= 0, got '{part}'.")
        values.append(round(val, 3))
    return values


def parse_crop_spec(raw: str) -> tuple[int, int, int, int]:
    """Parse pixel crop string 'w:h:x:y' with positive w/h and non-negative x/y."""
    parts = (raw or "").split(":")
    if len(parts) != 4:
        raise QcError(f"Invalid crop format '{raw}'; expected w:h:x:y.")
    try:
        w, h, x, y = (int(p) for p in parts)
    except ValueError as exc:
        raise QcError(f"Crop values must be integers: '{raw}'.") from exc
    if w <= 0 or h <= 0 or x < 0 or y < 0:
        raise QcError(f"Crop requires w>0, h>0, x>=0, y>=0; got '{raw}'.")
    return (w, h, x, y)


def cmd_inspect(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    t0 = time.monotonic()
    video_path = validate_input_file(args.video)
    out_dir = validate_output_dir(args.out_dir)

    if not (1 <= args.cols <= _MAX_GRID_DIM) or not (1 <= args.rows <= _MAX_GRID_DIM):
        raise QcError(f"cols and rows must be between 1 and {_MAX_GRID_DIM}.")
    if not (64 <= args.tile_width <= 1920):
        raise QcError("tile-width must be between 64 and 1920.")

    target_lufs = _ensure_finite(args.target_lufs, "target-lufs")
    tolerance_lu = _ensure_finite(args.tolerance_lu, "tolerance-lu")
    max_tp = _ensure_finite(args.max_tp, "max-tp")
    black_thresh = _ensure_finite(args.black_luma_threshold, "black-luma-threshold")
    cut_thresh = _ensure_finite(args.hard_cut_threshold, "hard-cut-threshold")

    if tolerance_lu < 0.0:
        raise QcError("tolerance-lu must be >= 0.")
    if not (0.0 <= black_thresh <= 255.0):
        raise QcError("black-luma-threshold must be between 0 and 255.")
    if not (0.0 < cut_thresh <= 1.0):
        raise QcError("hard-cut-threshold must be in (0, 1].")

    streams = probe_streams(video_path)
    sheet_path = out_dir / "contact_sheet.jpg"
    sample_timestamps = build_sample_timestamps(streams["duration_sec"], args.cols * args.rows)

    with ThreadPoolExecutor(max_workers=4) as pool:
        fut_luma = pool.submit(measure_first_frame_luma, video_path)
        fut_cuts = pool.submit(detect_hard_cuts, video_path, cut_thresh)
        fut_sheet = pool.submit(
            build_contact_sheet,
            video_path=video_path,
            out_path=sheet_path,
            timestamps=sample_timestamps,
            cols=args.cols,
            rows=args.rows,
            tile_width=args.tile_width,
        )
        fut_loud = pool.submit(measure_loudness, video_path) if streams["has_audio"] else None

        first_luma = fut_luma.result()
        hard_cuts = fut_cuts.result()
        overlay_used = fut_sheet.result()
        loud_raw = fut_loud.result() if fut_loud is not None else {
            "integrated_lufs": None,
            "lra_lu": None,
            "true_peak_dbfs": None,
        }

    violations: list[dict[str, Any]] = []

    integrated = loud_raw["integrated_lufs"]
    true_peak = loud_raw["true_peak_dbfs"]
    in_range: bool | None = None
    tp_ok: bool | None = None
    if streams["has_audio"]:
        if integrated is not None:
            in_range = (target_lufs - tolerance_lu) <= integrated <= (target_lufs + tolerance_lu)
            if not in_range:
                violations.append(
                    {
                        "code": "loudness_out_of_range",
                        "message": (
                            f"Integrated loudness {integrated} LUFS outside "
                            f"[{target_lufs - tolerance_lu:.2f}, {target_lufs + tolerance_lu:.2f}] LUFS."
                        ),
                    }
                )
        if true_peak is not None:
            tp_ok = true_peak <= max_tp
            if not tp_ok:
                violations.append(
                    {
                        "code": "true_peak_exceeded",
                        "message": f"True peak {true_peak} dBFS exceeds max {max_tp} dBFS.",
                    }
                )

    first_frame_black = first_luma <= black_thresh
    if first_frame_black:
        violations.append(
            {
                "code": "first_frame_black",
                "message": (
                    f"First frame (0.0s) mean luma {first_luma} <= threshold {black_thresh}."
                ),
            }
        )

    status = "violation" if violations else "pass"
    exit_code = EXIT_VIOLATION if (violations and args.fail_on_violation) else EXIT_OK

    payload = {
        "status": status,
        "command": "inspect",
        "video_path": str(video_path),
        "streams": streams,
        "loudness": {
            "integrated_lufs": integrated,
            "lra_lu": loud_raw["lra_lu"],
            "true_peak_dbfs": true_peak,
            "target_lufs": target_lufs,
            "tolerance_lu": tolerance_lu,
            "max_tp_dbfs": max_tp,
            "in_range": in_range,
            "true_peak_ok": tp_ok,
        },
        "visual": {
            "first_frame_luma_avg": first_luma,
            "black_luma_threshold": black_thresh,
            "first_frame_black": first_frame_black,
            "hard_cut_threshold": cut_thresh,
            "hard_cut_timestamps_sec": hard_cuts,
            "hard_cut_count": len(hard_cuts),
        },
        "contact_sheet": {
            "path": str(sheet_path),
            "cols": args.cols,
            "rows": args.rows,
            "tile_width": args.tile_width,
            "timestamps_sec": sample_timestamps,
            "timestamp_overlay": overlay_used,
            "file_size_bytes": sheet_path.stat().st_size,
        },
        "violations": violations,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }
    return exit_code, payload


def cmd_zoom_frames(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    t0 = time.monotonic()
    video_path = validate_input_file(args.video)
    out_path = validate_output_file(args.out)

    if not (64 <= args.tile_width <= 1920):
        raise QcError("tile-width must be between 64 and 1920.")

    timestamps = parse_timestamps_arg(args.timestamps)
    crop_tuple = parse_crop_spec(args.crop) if args.crop else None

    streams = probe_streams(video_path)
    duration = streams["duration_sec"]
    clamped_ts: list[float] = []
    for ts in timestamps:
        if ts > duration + _DURATION_TOL_SEC:
            raise QcError(f"Timestamp {ts}s exceeds video duration {duration}s.")
        clamped_ts.append(round(min(ts, max(0.0, duration - _DURATION_TOL_SEC)), 3))

    if crop_tuple is not None:
        cw, ch, cx, cy = crop_tuple
        if cx + cw > streams["width"] or cy + ch > streams["height"]:
            raise QcError(
                f"Crop {args.crop} exceeds video frame {streams['width']}x{streams['height']}."
            )

    count = len(clamped_ts)
    if count <= 3:
        cols, rows = count, 1
    else:
        cols, rows = 2, 2

    overlay_used = build_contact_sheet(
        video_path=video_path,
        out_path=out_path,
        timestamps=clamped_ts,
        cols=cols,
        rows=rows,
        tile_width=args.tile_width,
        crop=crop_tuple,
    )

    payload = {
        "status": "pass",
        "command": "zoom-frames",
        "video_path": str(video_path),
        "out_path": str(out_path),
        "timestamps_sec": clamped_ts,
        "crop": args.crop if args.crop else None,
        "cols": cols,
        "rows": rows,
        "tile_width": args.tile_width,
        "timestamp_overlay": overlay_used,
        "file_size_bytes": out_path.stat().st_size,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }
    return EXIT_OK, payload


def cmd_slice_audio(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    t0 = time.monotonic()
    video_path = validate_input_file(args.video)
    out_path = validate_output_file(args.out)

    start_sec = _ensure_finite(args.start, "start")
    end_sec = _ensure_finite(args.end, "end")
    if start_sec < 0.0:
        raise QcError("start must be >= 0.")
    if end_sec <= start_sec:
        raise QcError("end must be strictly greater than start.")

    streams = probe_streams(video_path)
    if not streams["has_audio"]:
        raise QcError(f"Video '{video_path.name}' contains no audio stream to slice.")

    duration = streams["duration_sec"]
    if start_sec >= duration:
        raise QcError(f"start ({start_sec}s) must be less than video duration ({duration}s).")
    if end_sec > duration + _DURATION_TOL_SEC:
        raise QcError(f"end ({end_sec}s) exceeds video duration ({duration}s).")
    effective_end = min(end_sec, duration)

    ffmpeg = require_binary("ffmpeg")
    cmd = [
        ffmpeg,
        "-y", "-nostats", "-hide_banner", "-loglevel", "error",
        "-ss", f"{start_sec:.3f}",
        "-to", f"{effective_end:.3f}",
        "-i", str(video_path),
        "-vn",
        "-acodec", "pcm_s16le",
        str(out_path),
    ]
    proc = _run_subprocess(cmd, "ffmpeg slice-audio")
    if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        detail = redact_secrets(proc.stderr.strip()[:300])
        raise QcError(f"Audio slice extraction failed: {detail}")

    payload = {
        "status": "pass",
        "command": "slice-audio",
        "video_path": str(video_path),
        "out_path": str(out_path),
        "start_sec": round(start_sec, 3),
        "end_sec": round(effective_end, 3),
        "duration_sec": round(effective_end - start_sec, 3),
        "file_size_bytes": out_path.stat().st_size,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }
    return EXIT_OK, payload


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="video_qc.py",
        description=(
            "Deterministic video QC CLI (inspect, zoom-frames, slice-audio) "
            "with structured --json output."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON on stdout (default for automation).",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_ins = sub.add_parser(
        "inspect",
        help="Stage 1 coarse QC: probe, loudness, first-frame luma, hard cuts, and contact sheet.",
    )
    p_ins.add_argument("--video", required=True, help="Input video file path.")
    p_ins.add_argument("--out-dir", required=True, help="Directory for contact_sheet.jpg.")
    p_ins.add_argument("--cols", type=int, default=3, help="Contact sheet columns (default: 3).")
    p_ins.add_argument("--rows", type=int, default=3, help="Contact sheet rows (default: 3).")
    p_ins.add_argument("--tile-width", type=int, default=480, help="Tile width in pixels (default: 480).")
    p_ins.add_argument("--target-lufs", type=float, default=-14.0, help="Target integrated LUFS (default: -14).")
    p_ins.add_argument("--tolerance-lu", type=float, default=1.5, help="Allowed LUFS tolerance (default: 1.5).")
    p_ins.add_argument("--max-tp", type=float, default=-0.5, help="Max true peak dBFS (default: -0.5).")
    p_ins.add_argument("--black-luma-threshold", type=float, default=32.0, help="First-frame black luma threshold (default: 32).")
    p_ins.add_argument("--hard-cut-threshold", type=float, default=0.35, help="Scene-cut threshold in (0,1] (default: 0.35).")
    p_ins.add_argument("--fail-on-violation", action="store_true", help="Exit 2 on QC policy violation.")
    p_ins.add_argument("--json", action="store_true", help="Emit structured JSON on stdout.")
    p_ins.set_defaults(handler=cmd_inspect)

    p_zoom = sub.add_parser(
        "zoom-frames",
        help="Stage 2 fine QC: extract 1-4 suspect timestamps (optional crop) into one zoom sheet.",
    )
    p_zoom.add_argument("--video", required=True, help="Input video file path.")
    p_zoom.add_argument("--timestamps", required=True, help="1-4 comma-separated timestamps in seconds.")
    p_zoom.add_argument("--crop", default=None, help="Optional pixel crop w:h:x:y.")
    p_zoom.add_argument("--tile-width", type=int, default=640, help="Tile width in pixels (default: 640).")
    p_zoom.add_argument("--out", required=True, help="Output zoom contact sheet JPEG path.")
    p_zoom.add_argument("--json", action="store_true", help="Emit structured JSON on stdout.")
    p_zoom.set_defaults(handler=cmd_zoom_frames)

    p_slice = sub.add_parser(
        "slice-audio",
        help="Extract a surgical PCM WAV slice for audio spot checks.",
    )
    p_slice.add_argument("--video", required=True, help="Input video file path.")
    p_slice.add_argument("--start", type=float, required=True, help="Slice start time in seconds.")
    p_slice.add_argument("--end", type=float, required=True, help="Slice end time in seconds.")
    p_slice.add_argument("--out", required=True, help="Output WAV file path.")
    p_slice.add_argument("--json", action="store_true", help="Emit structured JSON on stdout.")
    p_slice.set_defaults(handler=cmd_slice_audio)

    return parser


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(json.dumps(payload))


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False))
    try:
        code, payload = args.handler(args)
        _emit(payload, as_json=True if as_json else True)
        return code
    except QcError as exc:
        err_payload = {
            "status": "error",
            "command": getattr(args, "subcommand", None),
            "error": redact_secrets(str(exc)),
        }
        _emit(err_payload, as_json=True)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
