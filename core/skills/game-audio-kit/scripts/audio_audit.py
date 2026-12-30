#!/usr/bin/env python3
"""Deterministic game audio linter, SFX loudness auditor, and normalizer CLI."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_VIOLATION = 2

JS_TS_EXTS = frozenset({".ts", ".js", ".mts", ".mjs", ".cts", ".cjs", ".tsx", ".jsx"})
SFX_SCAN_EXTS = frozenset({".ogg", ".mp3", ".wav", ".m4a"})
SFX_OUT_EXTS = frozenset({".ogg", ".mp3", ".wav"})
SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", "dist", "build"})

_GAIN_VALUE_ASSIGN_RE = re.compile(
    r"(?P<obj>[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\.gain\.value\s*=(?!=)"
)
_RAMP_METHOD_NAMES = (
    "setTargetAtTime",
    "linearRampToValueAtTime",
    "exponentialRampToValueAtTime",
)
_EXP_RAMP_RE = re.compile(
    r"exponentialRampToValueAtTime\s*\(\s*(?P<val>[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)\s*,"
)
_SOURCE_CREATE_RE = re.compile(r"\b(?P<ctor>createOscillator|createBufferSource)\s*\(")
_ASSIGN_PREFIX_RE = re.compile(r"(?:const|let|var)\s+(?P<var>[A-Za-z_$][\w$]*)\s*=\s*[^;]*$")
_HTTP_URL_RE = re.compile(r"https?://[^\s\"'`<>()]+", re.IGNORECASE)
_LOCAL_HOST_RE = re.compile(r"^https?://(?:localhost|127\.0\.0\.1|\[\:\:1\])(?::\d+)?(?:/|$)", re.IGNORECASE)
_IGNORE_XMLNS_RE = re.compile(r"^https?://(?:www\.)?w3\.org/", re.IGNORECASE)

_SECRET_PATTERNS = (
    re.compile(r"(?i)(authorization\s*:\s*bearer\s+)[^\s\"',;]+"),
    re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret|password|passwd|auth)\s*[:=]\s*[\"']?)[^\s\"'&;,]+"),
    re.compile(r"(?<![A-Za-z0-9_-])sk-(?:proj-|live-|test-|ant-)?[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?<![A-Za-z0-9_-])ghp_[A-Za-z0-9]{12,}"),
    re.compile(r"(?<![A-Za-z0-9_-])github_pat_[A-Za-z0-9_]{12,}"),
    re.compile(r"(?<![A-Za-z0-9_-])(?:AKIA|ASIA)[0-9A-Z]{12,}"),
    re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE\s+KEY-----"),
)


def redact_secrets(text: str) -> str:
    """Redact common API keys, tokens, Bearer headers, PEM headers, and credential k/v pairs."""
    out = text
    for idx, pat in enumerate(_SECRET_PATTERNS):
        if idx < 3:
            out = pat.sub(r"\1[REDACTED]", out)
        else:
            out = pat.sub("[REDACTED]", out)
    return out


def _has_traversal_segment(raw_path: str) -> bool:
    if "\x00" in raw_path:
        return True
    parts = Path(raw_path).parts
    return ".." in parts


def _validate_input_dir(raw_path: Path) -> tuple[Path | None, str | None]:
    raw_str = str(raw_path)
    if _has_traversal_segment(raw_str):
        return None, f"path traversal segment rejected: {raw_str}"
    if os.path.islink(raw_str):
        return None, f"symlink directory rejected: {raw_str}"
    if not raw_path.exists():
        return None, f"directory not found: {raw_str}"
    if not raw_path.is_dir():
        return None, f"expected directory, got non-directory: {raw_str}"
    return raw_path, None


def _validate_input_file(raw_path: Path) -> tuple[Path | None, str | None]:
    raw_str = str(raw_path)
    if _has_traversal_segment(raw_str):
        return None, f"path traversal segment rejected: {raw_str}"
    if os.path.islink(raw_str):
        return None, f"symlink input file rejected: {raw_str}"
    if not raw_path.exists():
        return None, f"input file not found: {raw_str}"
    if not raw_path.is_file():
        return None, f"expected regular file, got non-file: {raw_str}"
    return raw_path, None


def _validate_output_file(raw_path: Path) -> tuple[Path | None, str | None]:
    raw_str = str(raw_path)
    if _has_traversal_segment(raw_str):
        return None, f"path traversal segment rejected: {raw_str}"
    if os.path.islink(raw_str):
        return None, f"symlink output path rejected: {raw_str}"
    if raw_path.exists() and raw_path.is_dir():
        return None, f"output path must not be a directory: {raw_str}"
    parent = raw_path.parent
    if os.path.islink(str(parent)):
        return None, f"symlink output parent directory rejected: {parent}"
    if raw_path.suffix.lower() not in SFX_OUT_EXTS:
        return None, f"unsupported output format '{raw_path.suffix}' (allowed: .ogg, .mp3, .wav)"
    return raw_path, None


def _walk_files_fail_closed(root: Path, allowed_exts: frozenset[str]) -> tuple[list[Path], str | None]:
    """Walk root deterministically, failing closed on any symlink file or directory encountered."""
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(str(root), followlinks=False):
        cur_dir = Path(dirpath)
        pruned: list[str] = []
        for dname in sorted(dirnames):
            if dname in SKIP_DIRS:
                continue
            dpath = cur_dir / dname
            if os.path.islink(str(dpath)):
                return [], f"symlink directory encountered inside target: {dpath}"
            pruned.append(dname)
        dirnames[:] = pruned

        for fname in sorted(filenames):
            fpath = cur_dir / fname
            if os.path.islink(str(fpath)):
                return [], f"symlink file encountered inside target: {fpath}"
            if fpath.suffix.lower() in allowed_exts:
                found.append(fpath)
    return sorted(found), None


def strip_js_comments(source: str) -> str:
    """Strip // and /* */ comments while preserving string literals and exact line count."""
    out: list[str] = []
    i = 0
    n = len(source)
    state = "code"  # code | line_comment | block_comment | sq | dq | bt
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if state == "code":
            if ch == "/" and nxt == "/":
                out.append("  ")
                i += 2
                state = "line_comment"
            elif ch == "/" and nxt == "*":
                out.append("  ")
                i += 2
                state = "block_comment"
            elif ch == "'":
                out.append(ch)
                i += 1
                state = "sq"
            elif ch == '"':
                out.append(ch)
                i += 1
                state = "dq"
            elif ch == "`":
                out.append(ch)
                i += 1
                state = "bt"
            else:
                out.append(ch)
                i += 1
        elif state == "line_comment":
            if ch == "\n":
                out.append("\n")
                state = "code"
            else:
                out.append(" ")
            i += 1
        elif state == "block_comment":
            if ch == "*" and nxt == "/":
                out.append("  ")
                i += 2
                state = "code"
            elif ch == "\n":
                out.append("\n")
                i += 1
            else:
                out.append(" ")
                i += 1
        else:
            quote = "'" if state == "sq" else ('"' if state == "dq" else "`")
            if ch == "\\" and i + 1 < n:
                out.append(ch)
                out.append(nxt)
                i += 2
            elif ch == quote:
                out.append(ch)
                i += 1
                state = "code"
            else:
                out.append(ch)
                i += 1
    return "".join(out)


def _has_nearby_ramp(lines: list[str], line_idx: int, obj_expr: str) -> bool:
    start = max(0, line_idx - 10)
    end = min(len(lines), line_idx + 11)
    window = "\n".join(lines[start:end])
    escaped = re.escape(obj_expr)
    ramp_alt = "|".join(_RAMP_METHOD_NAMES)
    return re.search(rf"{escaped}\.gain\.(?:{ramp_alt})\s*\(", window) is not None


def _snippet(raw_line: str) -> str:
    return redact_secrets(raw_line.strip())[:180]


def lint_webaudio_file(file_path: Path, rel_path: str) -> tuple[list[dict[str, Any]], bool, bool]:
    """Lint one JS/TS Web Audio file and return (violations, has_resume, has_visibility)."""
    text = file_path.read_text(encoding="utf-8", errors="replace")
    stripped = strip_js_comments(text)
    raw_lines = text.splitlines()
    code_lines = stripped.splitlines()
    violations: list[dict[str, Any]] = []

    has_resume = re.search(r"\.resume\s*\(", stripped) is not None
    has_visibility = "visibilitychange" in stripped

    # Rule (a): Abrupt .gain.value = mutations without nearby ramp/envelope
    for idx, line in enumerate(code_lines):
        for match in _GAIN_VALUE_ASSIGN_RE.finditer(line):
            obj_expr = match.group("obj")
            if not _has_nearby_ramp(code_lines, idx, obj_expr):
                violations.append(
                    {
                        "rule": "abrupt_gain_mutation",
                        "severity": "error",
                        "file": rel_path,
                        "line": idx + 1,
                        "message": f"Abrupt '{obj_expr}.gain.value =' mutation without ramp/envelope method.",
                        "snippet": _snippet(raw_lines[idx]),
                    }
                )

    # Rule (b): exponentialRampToValueAtTime(<= 0, ...) RangeError trap
    for idx, line in enumerate(code_lines):
        for match in _EXP_RAMP_RE.finditer(line):
            raw_val = match.group("val")
            try:
                val = float(raw_val)
            except ValueError:
                continue
            if val <= 0.0:
                violations.append(
                    {
                        "rule": "exponential_ramp_zero",
                        "severity": "error",
                        "file": rel_path,
                        "line": idx + 1,
                        "message": f"exponentialRampToValueAtTime({raw_val}, ...) throws RangeError for values <= 0.",
                        "snippet": _snippet(raw_lines[idx]),
                    }
                )

    # Rule (c): createOscillator() / createBufferSource() without corresponding .stop(
    for idx, line in enumerate(code_lines):
        for match in _SOURCE_CREATE_RE.finditer(line):
            ctor = match.group("ctor")
            prefix_match = _ASSIGN_PREFIX_RE.search(line[: match.start()])
            var_name = prefix_match.group("var") if prefix_match else None
            if var_name:
                has_stop = re.search(rf"\b{re.escape(var_name)}\.stop\s*\(", stripped) is not None
            else:
                has_stop = re.search(r"\.stop\s*\(", line[match.start() :]) is not None
            if not has_stop:
                label = f"{var_name} = ...{ctor}()" if var_name else f"{ctor}()"
                violations.append(
                    {
                        "rule": "unstopped_source_node",
                        "severity": "error",
                        "file": rel_path,
                        "line": idx + 1,
                        "message": f"Audio source node '{label}' has no corresponding .stop() call in file.",
                        "snippet": _snippet(raw_lines[idx]),
                    }
                )

    # Rule (e): External CDN / HTTP(S) audio URLs violating offline-first hygiene
    for idx, line in enumerate(code_lines):
        for match in _HTTP_URL_RE.finditer(line):
            url = match.group(0)
            if _LOCAL_HOST_RE.match(url) or _IGNORE_XMLNS_RE.match(url):
                continue
            violations.append(
                {
                    "rule": "external_audio_url",
                    "severity": "error",
                    "file": rel_path,
                    "line": idx + 1,
                    "message": "External HTTP(S) URL found in audio source; bundle local offline-first assets.",
                    "snippet": _snippet(raw_lines[idx]),
                }
            )

    return violations, has_resume, has_visibility


def cmd_lint_webaudio(src_dir: Path, fail_on_violation: bool) -> tuple[int, dict[str, Any]]:
    checked_dir, err = _validate_input_dir(src_dir)
    if err or checked_dir is None:
        return EXIT_FAIL, {"ok": False, "command": "lint-webaudio", "error": err or "invalid src directory"}

    files, walk_err = _walk_files_fail_closed(checked_dir, JS_TS_EXTS)
    if walk_err:
        return EXIT_FAIL, {"ok": False, "command": "lint-webaudio", "error": walk_err}

    violations: list[dict[str, Any]] = []
    any_resume = False
    any_visibility = False
    for fpath in files:
        rel = fpath.relative_to(checked_dir).as_posix()
        try:
            f_viols, has_resume, has_vis = lint_webaudio_file(fpath, rel)
        except OSError as exc:
            return EXIT_FAIL, {"ok": False, "command": "lint-webaudio", "error": f"read error for {rel}: {exc}"}
        violations.extend(f_viols)
        any_resume = any_resume or has_resume
        any_visibility = any_visibility or has_vis

    # Rule (d): Project-level unlock and visibilitychange hooks when audio files exist
    if files:
        if not any_resume:
            violations.append(
                {
                    "rule": "missing_gesture_unlock",
                    "severity": "warning",
                    "file": ".",
                    "line": 0,
                    "message": "No AudioContext user-gesture unlock helper (.resume()) detected across scanned files.",
                    "snippet": "",
                }
            )
        if not any_visibility:
            violations.append(
                {
                    "rule": "missing_visibility_hook",
                    "severity": "warning",
                    "file": ".",
                    "line": 0,
                    "message": "No 'visibilitychange' suspend/resume hook detected across scanned files.",
                    "snippet": "",
                }
            )

    errors_count = sum(1 for v in violations if v["severity"] == "error")
    warnings_count = sum(1 for v in violations if v["severity"] == "warning")
    passed = len(violations) == 0
    payload: dict[str, Any] = {
        "ok": True,
        "command": "lint-webaudio",
        "src": str(checked_dir),
        "files_scanned": len(files),
        "passed": passed,
        "violations_count": len(violations),
        "errors_count": errors_count,
        "warnings_count": warnings_count,
        "checks": {
            "has_gesture_unlock": any_resume if files else True,
            "has_visibility_hook": any_visibility if files else True,
        },
        "violations": violations,
    }
    rc = EXIT_VIOLATION if (fail_on_violation and not passed) else EXIT_OK
    return rc, payload


def _parse_finite_float(raw: Any) -> float | None:
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if text in ("", "-inf", "inf", "+inf", "nan", "n/a"):
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def parse_loudnorm_json(stderr_text: str) -> dict[str, float | None] | None:
    """Extract and parse the trailing loudnorm JSON measurement object from ffmpeg stderr."""
    matches = list(re.finditer(r"\{[^{}]*\"input_i\"[^{}]*\}", stderr_text, re.DOTALL))
    if not matches:
        return None
    raw_obj = matches[-1].group(0)
    try:
        data = json.loads(raw_obj)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    return {
        "input_i": _parse_finite_float(data.get("input_i")),
        "input_tp": _parse_finite_float(data.get("input_tp")),
        "input_lra": _parse_finite_float(data.get("input_lra")),
        "input_thresh": _parse_finite_float(data.get("input_thresh")),
        "target_offset": _parse_finite_float(data.get("target_offset")),
    }


def _require_media_binaries() -> tuple[str | None, str | None, str | None]:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        missing = [name for name, path in (("ffmpeg", ffmpeg), ("ffprobe", ffprobe)) if not path]
        return None, None, f"missing required binary on PATH: {', '.join(missing)}"
    return ffmpeg, ffprobe, None


def _probe_audio(ffprobe_bin: str, audio_path: Path) -> tuple[dict[str, Any] | None, str | None]:
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(audio_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False, shell=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"ffprobe failed on {audio_path.name}: {exc}"
    if proc.returncode != 0:
        return None, f"ffprobe error on {audio_path.name}: {redact_secrets(proc.stderr.strip()[:240])}"
    try:
        info = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return None, f"invalid ffprobe JSON for {audio_path.name}: {exc}"

    audio_stream = None
    for stream in info.get("streams", []):
        if stream.get("codec_type") == "audio":
            audio_stream = stream
            break
    if audio_stream is None:
        return None, f"no audio stream found in {audio_path.name}"

    fmt = info.get("format", {})
    duration_raw = audio_stream.get("duration") or fmt.get("duration")
    duration = _parse_finite_float(duration_raw)
    try:
        sample_rate = int(audio_stream.get("sample_rate", 0))
    except (TypeError, ValueError):
        sample_rate = 0
    try:
        channels = int(audio_stream.get("channels", 0))
    except (TypeError, ValueError):
        channels = 0

    return {
        "duration_sec": round(duration, 4) if duration is not None else None,
        "sample_rate": sample_rate,
        "channels": channels,
        "codec": str(audio_stream.get("codec_name", "")),
        "bytes": audio_path.stat().st_size,
    }, None


def _measure_loudnorm(
    ffmpeg_bin: str,
    audio_path: Path,
    target_lufs: float,
    max_tp: float,
) -> tuple[dict[str, float | None] | None, str | None]:
    filter_expr = f"loudnorm=I={target_lufs}:TP={max_tp}:LRA=11:print_format=json"
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-nostats",
        "-i",
        str(audio_path),
        "-af",
        filter_expr,
        "-f",
        "null",
        "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False, shell=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"ffmpeg loudnorm analysis failed on {audio_path.name}: {exc}"
    if proc.returncode != 0:
        return None, f"ffmpeg analysis error on {audio_path.name}: {redact_secrets(proc.stderr.strip()[:240])}"
    parsed = parse_loudnorm_json(proc.stderr)
    if parsed is None:
        return None, f"unable to parse loudnorm JSON output for {audio_path.name}"
    return parsed, None


def cmd_audit_sfx(
    sfx_dir: Path,
    target_lufs: float,
    tolerance_lu: float,
    max_tp: float,
    max_total_kb: float,
    fail_on_violation: bool,
) -> tuple[int, dict[str, Any]]:
    checked_dir, err = _validate_input_dir(sfx_dir)
    if err or checked_dir is None:
        return EXIT_FAIL, {"ok": False, "command": "audit-sfx", "error": err or "invalid sfx directory"}
    if tolerance_lu < 0 or max_total_kb <= 0 or not (-70.0 <= target_lufs < 0.0) or not (-20.0 <= max_tp <= 0.0):
        return EXIT_FAIL, {"ok": False, "command": "audit-sfx", "error": "invalid loudness or budget threshold value"}

    ffmpeg_bin, ffprobe_bin, bin_err = _require_media_binaries()
    if bin_err or not ffmpeg_bin or not ffprobe_bin:
        return EXIT_FAIL, {"ok": False, "command": "audit-sfx", "error": bin_err or "missing binaries"}

    files, walk_err = _walk_files_fail_closed(checked_dir, SFX_SCAN_EXTS)
    if walk_err:
        return EXIT_FAIL, {"ok": False, "command": "audit-sfx", "error": walk_err}

    file_reports: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []
    total_bytes = 0

    for fpath in files:
        rel = fpath.relative_to(checked_dir).as_posix()
        meta, probe_err = _probe_audio(ffprobe_bin, fpath)
        if probe_err or meta is None:
            return EXIT_FAIL, {"ok": False, "command": "audit-sfx", "error": probe_err or "probe error"}
        loud, loud_err = _measure_loudnorm(ffmpeg_bin, fpath, target_lufs, max_tp)
        if loud_err or loud is None:
            return EXIT_FAIL, {"ok": False, "command": "audit-sfx", "error": loud_err or "loudness error"}

        total_bytes += meta["bytes"]
        int_lufs = loud["input_i"]
        tp_dbtp = loud["input_tp"]
        file_failed = False

        if int_lufs is not None and abs(int_lufs - target_lufs) > tolerance_lu:
            file_failed = True
            violations.append(
                {
                    "rule": "loudness_out_of_tolerance",
                    "severity": "error",
                    "file": rel,
                    "measured": round(int_lufs, 2),
                    "target": target_lufs,
                    "tolerance": tolerance_lu,
                    "message": (
                        f"Integrated loudness {int_lufs:.2f} LUFS outside "
                        f"{target_lufs:.2f} +/- {tolerance_lu:.2f} LU."
                    ),
                }
            )
        if tp_dbtp is not None and tp_dbtp > max_tp:
            file_failed = True
            violations.append(
                {
                    "rule": "true_peak_exceeded",
                    "severity": "error",
                    "file": rel,
                    "measured": round(tp_dbtp, 2),
                    "limit": max_tp,
                    "message": f"True peak {tp_dbtp:.2f} dBTP exceeds limit {max_tp:.2f} dBTP.",
                }
            )

        file_reports.append(
            {
                "path": rel,
                "format": fpath.suffix.lstrip(".").lower(),
                "bytes": meta["bytes"],
                "duration_sec": meta["duration_sec"],
                "sample_rate": meta["sample_rate"],
                "channels": meta["channels"],
                "codec": meta["codec"],
                "integrated_lufs": round(int_lufs, 2) if int_lufs is not None else None,
                "true_peak_dbtp": round(tp_dbtp, 2) if tp_dbtp is not None else None,
                "status": "fail" if file_failed else "pass",
            }
        )

    total_kb = total_bytes / 1024.0
    if total_bytes > max_total_kb * 1024.0:
        violations.append(
            {
                "rule": "total_budget_exceeded",
                "severity": "error",
                "file": ".",
                "measured": round(total_kb, 2),
                "limit": max_total_kb,
                "message": f"Total SFX size {total_kb:.2f} KB exceeds budget {max_total_kb:.2f} KB.",
            }
        )

    passed = len(violations) == 0
    payload: dict[str, Any] = {
        "ok": True,
        "command": "audit-sfx",
        "dir": str(checked_dir),
        "passed": passed,
        "thresholds": {
            "target_lufs": target_lufs,
            "tolerance_lu": tolerance_lu,
            "max_tp": max_tp,
            "max_total_kb": max_total_kb,
        },
        "summary": {
            "file_count": len(file_reports),
            "total_bytes": total_bytes,
            "total_kb": round(total_kb, 2),
        },
        "files": file_reports,
        "violations_count": len(violations),
        "violations": violations,
    }
    rc = EXIT_VIOLATION if (fail_on_violation and not passed) else EXIT_OK
    return rc, payload


def _codec_args_for_ext(ext: str) -> list[str]:
    if ext == ".ogg":
        return ["-c:a", "libvorbis", "-q:a", "4"]
    if ext == ".mp3":
        return ["-c:a", "libmp3lame", "-q:a", "4"]
    return ["-c:a", "pcm_s16le"]


def cmd_normalize_sfx(
    in_path: Path,
    out_path: Path,
    target_lufs: float,
    max_tp: float,
    fade_ms: float,
) -> tuple[int, dict[str, Any]]:
    checked_in, in_err = _validate_input_file(in_path)
    if in_err or checked_in is None:
        return EXIT_FAIL, {"ok": False, "command": "normalize-sfx", "error": in_err or "invalid input"}

    checked_out, out_err = _validate_output_file(out_path)
    if out_err or checked_out is None:
        return EXIT_FAIL, {"ok": False, "command": "normalize-sfx", "error": out_err or "invalid output"}

    if checked_in.resolve(strict=False) == checked_out.resolve(strict=False):
        return EXIT_FAIL, {
            "ok": False,
            "command": "normalize-sfx",
            "error": "input and output paths must differ to prevent in-place truncation",
        }
    if fade_ms < 0 or not (-70.0 <= target_lufs < 0.0) or not (-20.0 <= max_tp <= 0.0):
        return EXIT_FAIL, {
            "ok": False,
            "command": "normalize-sfx",
            "error": "invalid normalization parameters (require -70<=target_lufs<0, -20<=max_tp<=0, fade_ms>=0)",
        }

    ffmpeg_bin, ffprobe_bin, bin_err = _require_media_binaries()
    if bin_err or not ffmpeg_bin or not ffprobe_bin:
        return EXIT_FAIL, {"ok": False, "command": "normalize-sfx", "error": bin_err or "missing binaries"}

    before_meta, probe_err = _probe_audio(ffprobe_bin, checked_in)
    if probe_err or before_meta is None:
        return EXIT_FAIL, {"ok": False, "command": "normalize-sfx", "error": probe_err or "probe error"}

    before_loud, loud_err = _measure_loudnorm(ffmpeg_bin, checked_in, target_lufs, max_tp)
    if loud_err or before_loud is None:
        return EXIT_FAIL, {"ok": False, "command": "normalize-sfx", "error": loud_err or "loudnorm error"}

    can_two_pass = all(
        before_loud.get(k) is not None
        for k in ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")
    )
    if can_two_pass:
        ln_filter = (
            f"loudnorm=I={target_lufs}:TP={max_tp}:LRA=11"
            f":measured_I={before_loud['input_i']}"
            f":measured_TP={before_loud['input_tp']}"
            f":measured_LRA={before_loud['input_lra']}"
            f":measured_thresh={before_loud['input_thresh']}"
            f":offset={before_loud['target_offset']}"
            ":linear=true"
        )
    else:
        ln_filter = f"loudnorm=I={target_lufs}:TP={max_tp}:LRA=11"

    filters = [ln_filter]
    duration = before_meta["duration_sec"]
    applied_fade_ms = 0.0
    if fade_ms > 0.0 and duration is not None and duration > 0.0:
        fade_sec = min(fade_ms / 1000.0, duration / 2.0)
        fade_out_st = max(0.0, duration - fade_sec)
        if fade_sec > 0.0:
            filters.append(f"afade=t=in:st=0:d={fade_sec:.6f}")
            filters.append(f"afade=t=out:st={fade_out_st:.6f}:d={fade_sec:.6f}")
            applied_fade_ms = round(fade_sec * 1000.0, 2)

    checked_out.parent.mkdir(parents=True, exist_ok=True)
    ext = checked_out.suffix.lower()
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{checked_out.stem}.",
        suffix=ext,
        dir=str(checked_out.parent),
    )
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-y",
            "-i",
            str(checked_in),
            "-af",
            ",".join(filters),
        ]
        if before_meta["sample_rate"] > 0:
            cmd.extend(["-ar", str(before_meta["sample_rate"])])
        cmd.extend(_codec_args_for_ext(ext))
        cmd.append(str(tmp_path))

        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False, shell=False)
        if proc.returncode != 0:
            return EXIT_FAIL, {
                "ok": False,
                "command": "normalize-sfx",
                "error": f"ffmpeg encode failed: {redact_secrets(proc.stderr.strip()[:240])}",
            }

        after_meta, a_probe_err = _probe_audio(ffprobe_bin, tmp_path)
        if a_probe_err or after_meta is None:
            return EXIT_FAIL, {
                "ok": False,
                "command": "normalize-sfx",
                "error": f"post-write verification failed: {a_probe_err}",
            }
        after_loud, a_loud_err = _measure_loudnorm(ffmpeg_bin, tmp_path, target_lufs, max_tp)
        if a_loud_err or after_loud is None:
            return EXIT_FAIL, {
                "ok": False,
                "command": "normalize-sfx",
                "error": f"post-write loudness check failed: {a_loud_err}",
            }

        if os.path.islink(str(checked_out)):
            return EXIT_FAIL, {
                "ok": False,
                "command": "normalize-sfx",
                "error": f"refusing to replace symlink output path: {checked_out}",
            }
        os.replace(str(tmp_path), str(checked_out))
    except (OSError, subprocess.TimeoutExpired) as exc:
        return EXIT_FAIL, {"ok": False, "command": "normalize-sfx", "error": f"normalize failed: {exc}"}
    finally:
        if tmp_path.exists() or os.path.islink(str(tmp_path)):
            try:
                tmp_path.unlink()
            except OSError:
                pass

    return EXIT_OK, {
        "ok": True,
        "command": "normalize-sfx",
        "input": str(checked_in),
        "output": str(checked_out),
        "two_pass_used": can_two_pass,
        "target_lufs": target_lufs,
        "max_tp": max_tp,
        "fade_ms": applied_fade_ms,
        "before": {
            "bytes": before_meta["bytes"],
            "duration_sec": before_meta["duration_sec"],
            "sample_rate": before_meta["sample_rate"],
            "channels": before_meta["channels"],
            "integrated_lufs": round(before_loud["input_i"], 2) if before_loud["input_i"] is not None else None,
            "true_peak_dbtp": round(before_loud["input_tp"], 2) if before_loud["input_tp"] is not None else None,
        },
        "after": {
            "bytes": checked_out.stat().st_size,
            "duration_sec": after_meta["duration_sec"],
            "sample_rate": after_meta["sample_rate"],
            "channels": after_meta["channels"],
            "integrated_lufs": round(after_loud["input_i"], 2) if after_loud["input_i"] is not None else None,
            "true_peak_dbtp": round(after_loud["input_tp"], 2) if after_loud["input_tp"] is not None else None,
        },
    }


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
        return
    if not payload.get("ok"):
        print(f"ERROR: {payload.get('error', 'unknown error')}", file=sys.stderr)
        return
    cmd = payload.get("command")
    if cmd == "lint-webaudio":
        status = "PASS" if payload["passed"] else "FAIL"
        print(
            f"[{status}] lint-webaudio: {payload['files_scanned']} file(s), "
            f"{payload['errors_count']} error(s), {payload['warnings_count']} warning(s)"
        )
        for v in payload["violations"]:
            print(f"  [{v['severity']}] {v['rule']} {v['file']}:{v['line']} - {v['message']}")
    elif cmd == "audit-sfx":
        status = "PASS" if payload["passed"] else "FAIL"
        s = payload["summary"]
        print(
            f"[{status}] audit-sfx: {s['file_count']} file(s), "
            f"{s['total_kb']} KB, {payload['violations_count']} violation(s)"
        )
        for v in payload["violations"]:
            print(f"  [{v['severity']}] {v['rule']} {v['file']} - {v['message']}")
    elif cmd == "normalize-sfx":
        print(
            f"[PASS] normalize-sfx: {payload['input']} -> {payload['output']} "
            f"(two_pass={payload['two_pass_used']}, after_lufs={payload['after']['integrated_lufs']}, "
            f"after_tp={payload['after']['true_peak_dbtp']})"
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="audio_audit.py",
        description="Game audio static linter, SFX loudness auditor, and two-pass normalizer (--json supported).",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output on stdout.")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_lint = sub.add_parser(
        "lint-webaudio",
        help="Static linter for Web Audio JS/TS code hygiene.",
    )
    p_lint.add_argument("--src", required=True, help="Path to source audio directory.")
    p_lint.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 2 when any lint violation is detected.",
    )
    p_lint.add_argument("--json", action="store_true", help="Emit structured JSON output on stdout.")

    p_audit = sub.add_parser(
        "audit-sfx",
        help="Measure SFX duration, format, size budget, LUFS, and true peak via ffprobe/ffmpeg.",
    )
    p_audit.add_argument("--dir", required=True, help="Path to SFX directory (.ogg, .mp3, .wav, .m4a).")
    p_audit.add_argument("--target-lufs", type=float, default=-16.0, help="Target integrated LUFS (default: -16).")
    p_audit.add_argument("--tolerance-lu", type=float, default=1.5, help="Allowed +/- LU tolerance (default: 1.5).")
    p_audit.add_argument("--max-tp", type=float, default=-1.5, help="Max true peak dBTP (default: -1.5).")
    p_audit.add_argument("--max-total-kb", type=float, default=180.0, help="Total SFX byte budget in KB (default: 180).")
    p_audit.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 2 when any audit violation is detected.",
    )
    p_audit.add_argument("--json", action="store_true", help="Emit structured JSON output on stdout.")

    p_norm = sub.add_parser(
        "normalize-sfx",
        help="Two-pass ffmpeg loudnorm normalization with anti-click fades and post-write verification.",
    )
    p_norm.add_argument("--in", dest="in_path", required=True, help="Input audio file path.")
    p_norm.add_argument("--out", dest="out_path", required=True, help="Output audio path (.ogg, .mp3, .wav).")
    p_norm.add_argument("--target-lufs", type=float, default=-16.0, help="Target integrated LUFS (default: -16).")
    p_norm.add_argument("--max-tp", type=float, default=-1.5, help="Max true peak dBTP (default: -1.5).")
    p_norm.add_argument("--fade-ms", type=float, default=8.0, help="Anti-click fade-in/out duration in ms (default: 8).")
    p_norm.add_argument("--json", action="store_true", help="Emit structured JSON output on stdout.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = bool(args.json)

    if args.subcommand == "lint-webaudio":
        rc, payload = cmd_lint_webaudio(Path(args.src), bool(args.fail_on_violation))
    elif args.subcommand == "audit-sfx":
        rc, payload = cmd_audit_sfx(
            sfx_dir=Path(args.dir),
            target_lufs=float(args.target_lufs),
            tolerance_lu=float(args.tolerance_lu),
            max_tp=float(args.max_tp),
            max_total_kb=float(args.max_total_kb),
            fail_on_violation=bool(args.fail_on_violation),
        )
    elif args.subcommand == "normalize-sfx":
        rc, payload = cmd_normalize_sfx(
            in_path=Path(args.in_path),
            out_path=Path(args.out_path),
            target_lufs=float(args.target_lufs),
            max_tp=float(args.max_tp),
            fade_ms=float(args.fade_ms),
        )
    else:  # pragma: no cover
        rc, payload = EXIT_FAIL, {"ok": False, "error": f"unknown subcommand: {args.subcommand}"}

    _emit(payload, as_json)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
